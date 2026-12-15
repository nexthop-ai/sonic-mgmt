# Copyright 2026 Nexthop Systems Inc. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""
Unit tests for set_mgmt_vrf in tests/gnmi/helper.py, against a fake DUT whose eth0 joins or leaves the mgmt VRF
a few polls after the command, as it does while hostcfgd restarts interfaces-config.

Run from the repository root:
    python3 -m pytest --noconftest tests/gnmi/unit_tests/ -v
"""
import pytest
from pytest_ansible.errors import (
    AnsibleConnectionFailure as PytestAnsibleConnectionFailure,
)

from ansible.errors import AnsibleConnectionFailure
from tests.common import utilities
from tests.gnmi import helper
from tests.gnmi.helper import set_mgmt_vrf

ETH0_DEFAULT = "2: eth0: <BROADCAST,MULTICAST,UP,LOWER_UP> mtu 1500 qdisc mq state UP mode DEFAULT"
ETH0_IN_MGMT = "2: eth0: <BROADCAST,MULTICAST,UP,LOWER_UP> mtu 1500 qdisc mq master mgmt state UP mode DEFAULT"


class ConnectionDropped(Exception):
    pass


class FakeDut:
    mgmt_ip = "192.0.2.1"

    def __init__(self, in_mgmt, polls_until_moved, dropped_polls=0, cli_error=None, cli_applied=False):
        self.in_mgmt, self.polls_left, self.dropped_polls = in_mgmt, polls_until_moved, dropped_polls
        self.cli_error, self.cli_applied, self.target = cli_error, cli_applied, in_mgmt
        self.commands = []

    def shell(self, cmd, **kwargs):
        assert not kwargs, "set_mgmt_vrf must let a failing command fail the test"
        self.commands.append(cmd)
        if cmd.startswith("sudo config vrf "):
            if self.cli_error and not self.cli_applied:
                raise self.cli_error
            self.target = cmd.split()[3] == "add"
            if self.cli_error:
                raise self.cli_error
            return {"stdout": ""}
        assert cmd == "ip -o link show dev eth0"
        if self.dropped_polls:
            self.dropped_polls -= 1
            raise ConnectionDropped("Host unreachable")
        if self.polls_left == 0:
            self.in_mgmt = self.target
        else:
            self.polls_left -= 1
        return {"stdout": ETH0_IN_MGMT if self.in_mgmt else ETH0_DEFAULT}


@pytest.fixture(autouse=True)
def start_delays(monkeypatch):
    """wait_until without its sleeps; returns the start delays it was asked for."""
    real_wait_until, delays = utilities.wait_until, []

    def wait_until(timeout, interval, delay, condition):
        delays.append(delay)
        return real_wait_until(timeout, 0, 0, condition)

    monkeypatch.setattr(helper, "wait_until", wait_until)
    return delays


@pytest.mark.parametrize("enable", [True, False])
def test_waits_until_eth0_moves(enable):
    dut = FakeDut(in_mgmt=not enable, polls_until_moved=3)
    set_mgmt_vrf(dut, enable)
    assert dut.commands[0] == "sudo config vrf %s mgmt" % ("add" if enable else "del")
    assert dut.commands.count("ip -o link show dev eth0") == 4
    assert dut.in_mgmt == enable


def test_rides_out_the_ssh_drop(monkeypatch):
    # wait_until logs the swallowed error with a format field only the repo conftest provides.
    monkeypatch.setattr(utilities.logger, "disabled", True)
    dut = FakeDut(in_mgmt=False, polls_until_moved=1, dropped_polls=3)
    set_mgmt_vrf(dut, True)
    assert dut.commands.count("ip -o link show dev eth0") == 5
    assert dut.in_mgmt


@pytest.mark.parametrize("error", [AnsibleConnectionFailure, PytestAnsibleConnectionFailure])
@pytest.mark.parametrize("enable", [True, False])
def test_ssh_drop_on_the_command_is_not_a_failure(enable, error, start_delays):
    dut = FakeDut(in_mgmt=not enable, polls_until_moved=1, cli_error=error("Host unreachable"), cli_applied=True)
    set_mgmt_vrf(dut, enable)
    assert dut.in_mgmt == enable
    assert start_delays == [5]


def test_unreachable_dut_fails_on_the_poll(monkeypatch):
    monkeypatch.setattr(helper, "wait_until", lambda timeout, interval, delay, condition: condition())
    dut = FakeDut(in_mgmt=False, polls_until_moved=0, cli_error=AnsibleConnectionFailure("Host unreachable"))
    with pytest.raises(pytest.fail.Exception, match="eth0 did not move into the management VRF"):
        set_mgmt_vrf(dut, True)


def test_rejected_cli_fails_at_once():
    dut = FakeDut(in_mgmt=True, polls_until_moved=0, cli_error=RuntimeError("SYSLOG_SERVER uses vrf mgmt"))
    with pytest.raises(RuntimeError, match="SYSLOG_SERVER"):
        set_mgmt_vrf(dut, False)
    assert dut.commands == ["sudo config vrf del mgmt"]


def test_fails_when_eth0_never_moves(monkeypatch):
    monkeypatch.setattr(helper, "wait_until", lambda timeout, interval, delay, condition: condition())
    dut = FakeDut(in_mgmt=False, polls_until_moved=10)
    with pytest.raises(pytest.fail.Exception, match="eth0 did not move into the management VRF"):
        set_mgmt_vrf(dut, True)
