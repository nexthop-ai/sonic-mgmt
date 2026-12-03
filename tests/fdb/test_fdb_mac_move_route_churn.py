# Copyright 2026 Nexthop Systems Inc. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""MAC moves of L3 neighbors during route add/remove churn.

Moving a neighbor's MAC between ports updates that neighbor's next hop in
hardware while routes through those neighbors are being added and removed.
A platform that does not serialize these two hardware updates can corrupt its
route table, so that a later route operation crashes syncd.
"""
import ipaddress
import logging
import time

import pytest

from tests.common.config_reload import config_reload
from tests.common.helpers.assertions import pytest_assert
from tests.common.utilities import wait_until
from .test_fdb_mac_move import (
    _provision_l2_storm_ports,
    _restore_storm_ports,
    _select_storm_ports,
    _start_storm_sender,
    _stop_storm_sender,
    STORM_SENDER_LOG,
)
from .utils import IntToMac, MacToInt

logger = logging.getLogger(__name__)

pytestmark = [
    pytest.mark.topology('any'),
    # The storm floods syslog with MAC-move/ARP noise; failures are judged by
    # the targeted checks below instead.
    pytest.mark.disable_loganalyzer,
]

VLAN_ID = 3999
SVI_PREFIX = "10.98.0.1/22"
NEIGH_BASE = ipaddress.ip_address("10.98.0.10")
ROUTE_BASE = ipaddress.ip_address("198.18.0.0")
NUM_NEIGHBORS = 1000
NEIGH_MAC_BASE = "02:56:00:00:00:00"
STORM_PPS = 20000
# Below this rate the storm is treated as stalled; the threshold leaves
# headroom for pacing jitter on the PTF host.
STORM_MIN_PPS = STORM_PPS // 4
ROUTE_HOLD_SECONDS = 20
ROUTE_GAP_SECONDS = 5
IP_BATCH_LINES = 400

# With no completeness level the 'confident' count runs: on an affected image
# the crash has been seen as late as the third cycle.
DEFAULT_LEVEL = 'confident'
CYCLES_LEVEL_MAP = {
    'debug': 5,
    'basic': 10,
    'confident': 25,
    'thorough': 50,
    'diagnose': 100,
}

# Route or next-hop programming errors reported by syncd.
FAILURE_REGEX = r"(ERR|CRIT|ALERT|EMERG) syncd[#]syncd: .*SAI_API_(ROUTE|NEIGHBOR|NEXT_HOP)\b"


def _neighbors():
    mac_base = MacToInt(NEIGH_MAC_BASE)
    return [(NEIGH_BASE + i, IntToMac(mac_base + i)) for i in range(NUM_NEIGHBORS)]


def _ip_batch(duthost, lines):
    for start in range(0, len(lines), IP_BATCH_LINES):
        chunk = "\n".join(lines[start:start + IP_BATCH_LINES])
        duthost.shell("sudo ip -force -batch - <<'EOF'\n{}\nEOF".format(chunk),
                      module_ignore_errors=True)


def _set_neighbors(duthost, neighbors, action):
    dev = "Vlan{}".format(VLAN_ID)
    if action == "add":
        lines = ["neigh replace {} lladdr {} dev {} nud permanent".format(ip, mac, dev)
                 for ip, mac in neighbors]
    else:
        lines = ["neigh del {} dev {}".format(ip, dev) for ip, _ in neighbors]
    _ip_batch(duthost, lines)


def _set_routes(duthost, neighbors, action):
    verb = "replace" if action == "add" else "del"
    lines = ["route {} {}/32 via {}".format(verb, ROUTE_BASE + i, ip)
             for i, (ip, _) in enumerate(neighbors)]
    _ip_batch(duthost, lines)


def _asic_route_count(duthost):
    # -1 on a failed read, so it never passes for "all routes removed".
    res = duthost.shell(
        "sonic-db-cli ASIC_DB KEYS 'ASIC_STATE:SAI_OBJECT_TYPE_ROUTE_ENTRY:*\"dest\":\"198.18.*'",
        module_ignore_errors=True)
    if res['rc'] != 0:
        return -1
    return sum(1 for line in res['stdout_lines'] if '"dest"' in line)


def _syncd_state(duthost):
    # A dead syncd may be restarted (autorestart on) or leave the container
    # stopped or running without the process (autorestart off); detect all.
    started = duthost.shell("docker inspect -f '{{.State.StartedAt}}' syncd",
                            module_ignore_errors=True)['stdout'].strip()
    alive = duthost.shell("docker exec syncd pgrep -x syncd",
                          module_ignore_errors=True)['rc'] == 0
    return started, alive


def _orchagent_alive(duthost):
    return duthost.shell("docker exec swss pgrep -x orchagent", module_ignore_errors=True)['rc'] == 0


def _syncd_cores(duthost):
    out = duthost.shell("ls /var/core/ 2>/dev/null | grep -c '^syncd' || true")['stdout'].strip()
    return int(out or 0)


def _failure_lines(duthost):
    # Read rotated files too: the storm can rotate syslog mid-test. Returned as
    # a set so a line read twice during rotation counts once, and comparing
    # against the baseline set ignores pre-existing lines rotating away.
    # "syncd[#]" keeps the syslog record of this very command from matching.
    out = duthost.shell(
        "sudo zgrep -hE '{}' /var/log/syslog* 2>/dev/null".format(FAILURE_REGEX),
        module_ignore_errors=True)['stdout']
    return set(line for line in out.splitlines() if line.strip())


def _storm_status(ptfhost, pid, reports_seen):
    """Return (ok, reports, detail). The sender logs "pkts=<n> pps=<rate>" every
    STORM_REPORT_INTERVAL and keeps looping on send errors, so a live process
    alone does not prove frames are leaving; require a new report at a
    sufficient rate and no send errors."""
    alive = ptfhost.shell("kill -0 {}".format(pid), module_ignore_errors=True)['rc'] == 0
    log = ptfhost.shell("cat {}".format(STORM_SENDER_LOG), module_ignore_errors=True)['stdout']
    rates = [int(line.split("pps=")[1]) for line in log.splitlines()
             if line.startswith("pkts=") and "pps=" in line]
    send_errors = sum(1 for line in log.splitlines() if line.startswith("send error"))
    last_pps = rates[-1] if rates else 0
    ok = alive and len(rates) > reports_seen and last_pps >= STORM_MIN_PPS and send_errors == 0
    detail = "alive={} new_reports={} last_pps={} send_errors={}".format(
        alive, len(rates) - reports_seen, last_pps, send_errors)
    return ok, len(rates), detail


def _learned_neighbor_macs(duthost, samples=3):
    # A single FDB snapshot can catch a MAC mid-move, so count the union of
    # a few snapshots.
    out = duthost.shell(
        "for i in $(seq {n}); do show mac -v {vlan}; sleep 1; done | grep -oi '{prefix}[0-9a-f:]*'".format(
            n=samples, vlan=VLAN_ID, prefix=NEIGH_MAC_BASE[:9]),
        module_ignore_errors=True)['stdout']
    return len(set(out.lower().split()))


def _dut_health(duthost, baseline):
    started, alive = _syncd_state(duthost)
    return {
        "syncd_alive": alive,
        "orchagent_alive": _orchagent_alive(duthost),
        "syncd_restarted": started != baseline["syncd_started_at"],
        "new_syncd_cores": _syncd_cores(duthost) - baseline["syncd_cores"],
        "new_failure_lines": _failure_lines(duthost) - baseline["failure_lines"],
    }


def _crashed(health):
    return not (health["syncd_alive"] and health["orchagent_alive"]) \
        or health["syncd_restarted"] or health["new_syncd_cores"] > 0


def test_fdb_mac_move_route_churn(duthosts, rand_one_dut_hostname, ptfhost, tbinfo,
                                  get_function_completeness_level):
    """Flap the MACs of 1000 neighbors between two ports while repeatedly adding
    and removing a /32 route through each neighbor.

    A syncd or orchagent crash, the storm stopping, or a neighbor MAC missing
    from the FDB fails the test at the end of the cycle in which it is seen.
    A logged route/next-hop programming error does not stop the run, since the
    crash it leads to can come cycles later; it fails the test only after the
    last cycle, as does a cycle whose routes did not reach or leave ASIC_DB
    within the wait time.
    """
    duthost = duthosts[rand_one_dut_hostname]
    if duthost.is_multi_asic:
        pytest.skip("Liveness checks assume a single syncd/swss container")
    cycles = CYCLES_LEVEL_MAP[(get_function_completeness_level or DEFAULT_LEVEL).lower()]

    conf_facts = duthost.config_facts(host=duthost.hostname, source="persistent")['ansible_facts']
    mg_facts = duthost.get_extended_minigraph_facts(tbinfo)
    storm_ports = _select_storm_ports(conf_facts, ptfhost, mg_facts, count=2)
    dut_ports = [p[0] for p in storm_ports]
    ptf_ifaces = [p[2] for p in storm_ports]
    neighbors = _neighbors()

    baseline = {
        "syncd_started_at": _syncd_state(duthost)[0],
        "syncd_cores": _syncd_cores(duthost),
        "failure_lines": _failure_lines(duthost),
    }

    removed_ips, removed_lags = _provision_l2_storm_ports(duthost, conf_facts, VLAN_ID, dut_ports)
    storm_pid = None
    storm_reports = 0
    routes_added = False
    crashed = False
    missed_cycles = []
    failure_lines = set()
    try:
        duthost.shell("config interface ip add Vlan{} {}".format(VLAN_ID, SVI_PREFIX))
        svi_ip = SVI_PREFIX.split("/")[0]
        pytest_assert(wait_until(30, 2, 0, lambda: svi_ip in duthost.shell(
            "ip -4 addr show Vlan{}".format(VLAN_ID), module_ignore_errors=True)['stdout']),
            "SVI address {} not applied to Vlan{}".format(SVI_PREFIX, VLAN_ID))
        _set_neighbors(duthost, neighbors, "add")
        storm_pid = _start_storm_sender(ptfhost, ptf_ifaces, duthost.facts['router_mac'],
                                        vlan_tag=VLAN_ID, pps=STORM_PPS,
                                        num_macs=NUM_NEIGHBORS, mac_base=NEIGH_MAC_BASE)
        logger.info("Storm on %s (DUT %s), %d cycles", ptf_ifaces, dut_ports, cycles)

        for cycle in range(cycles):
            routes_added = True
            _set_routes(duthost, neighbors, "add")
            programmed = wait_until(ROUTE_HOLD_SECONDS, 2, 0,
                                    lambda: _asic_route_count(duthost) >= NUM_NEIGHBORS)
            time.sleep(ROUTE_HOLD_SECONDS)
            _set_routes(duthost, neighbors, "del")
            routes_added = False
            removed = wait_until(ROUTE_HOLD_SECONDS * 3, 2, 0,
                                 lambda: _asic_route_count(duthost) == 0)
            health = _dut_health(duthost, baseline)
            failure_lines |= health.pop("new_failure_lines")
            storm_ok, storm_reports, storm_detail = _storm_status(ptfhost, storm_pid, storm_reports)
            learned = _learned_neighbor_macs(duthost)
            logger.info("cycle %d/%d: programmed=%s removed=%s storm(%s) learned_neighbor_macs=%d "
                        "failure_lines=%d %s", cycle + 1, cycles, programmed, removed, storm_detail, learned,
                        len(failure_lines), health)
            crashed = _crashed(health)
            pytest_assert(not crashed,
                          "cycle {}/{}: syncd/orchagent crashed: {}; failure lines:\n{}".format(
                              cycle + 1, cycles, health, "\n".join(sorted(failure_lines))))
            pytest_assert(storm_ok and learned == NUM_NEIGHBORS,
                          "cycle {}/{}: MAC-move storm not running ({}, neighbor MACs in FDB={}/{})".format(
                              cycle + 1, cycles, storm_detail, learned, NUM_NEIGHBORS))
            if not (programmed and removed):
                missed_cycles.append(cycle + 1)
            time.sleep(ROUTE_GAP_SECONDS)

        problems = []
        if failure_lines:
            problems.append("{} route/next-hop programming error lines logged:\n{}".format(
                len(failure_lines), "\n".join(sorted(failure_lines))))
        if missed_cycles:
            problems.append("cycles {} did not program/remove all routes in ASIC_DB in time".format(missed_cycles))
        pytest_assert(not problems, "{} cycles without a crash, but {}".format(cycles, "; ".join(problems)))
    finally:
        if storm_pid:
            _stop_storm_sender(ptfhost, storm_pid)
            logger.info("storm log tail:\n%s", ptfhost.shell(
                "tail -n 5 {}".format(STORM_SENDER_LOG), module_ignore_errors=True)['stdout'])
        if routes_added:
            _set_routes(duthost, neighbors, "del")
        _set_neighbors(duthost, neighbors, "del")
        duthost.shell("config interface ip remove Vlan{} {}".format(VLAN_ID, SVI_PREFIX),
                      module_ignore_errors=True)
        _restore_storm_ports(duthost, VLAN_ID, dut_ports, removed_ips, removed_lags)
        if crashed or failure_lines or missed_cycles:
            # Autorestart may be off, or a failed route removal may leave the
            # VLAN RIF and routes behind; reload so later tests start clean.
            config_reload(duthost, safe_reload=True)
