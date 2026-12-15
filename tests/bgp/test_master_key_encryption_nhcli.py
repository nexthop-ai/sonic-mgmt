import json
import logging
import os
import re
import shlex
import uuid

import pytest

from tests.common.helpers.assertions import pytest_assert
from tests.common.helpers.master_key_manager import MARKER_TAG, MASTER_KEY_FILE, SECRET_PATTERN_FILE, \
    assert_text_absent, disable_encryption, encrypted_with, get_registry_status, master_key_state_left, \
    registered_secret_count, run_search
from tests.common.helpers.syslog_helpers import RELP_RECONNECT_IGNORE_REGEX, capture_remote_syslog, \
    is_mgmt_vrf_enabled, read_syslog_payloads
from tests.common.utilities import is_root_access_only, load_json_file, wait_until
from tests.common.gcu_utils import create_checkpoint, rollback_or_reload
from tests.common.config_reload import config_reload
from tests.common.devices.sonic import is_ip_address
from tests.common.reboot import reboot
from tests.bgp.bgp_helpers import get_test_peerings

"""
nhcli counterpart of tests/bgp/test_master_key_encryption.py: the same master key
encryption scenario, using BGP neighbor and peer group MD5 password as the real
deployment scenario, but driving the mutating master-key-manager actions through
nhcli's config-mode `encryption-key ...` command instead of the `master-key-manager`
CLI directly.

nhcli's `encryption-key` verb is a non-schema config-mode command, reachable through `nhcli -f
<script>` (this suite) or interactively; it stages state that only takes effect
at `commit`, after the candidate configuration is applied. It shells out to the
same `master-key-manager` binary the reference test drives directly:

    nhcli command                          -> master-key-manager equivalent
    encryption-key generate                -> set --generate    (stage only)
    encryption-key encryption true         -> activate
    encryption-key encryption false        -> deactivate

nhcli has no typed-key form: `master-key-manager` takes a typed key only on its command line,
where process listings and accounting would expose it, so nhcli refuses `encryption-key set
<value>`. Every key in this suite is generated, and read back from the key file to verify it.

`encryption-key generate` alone only stages a *candidate* key -- exactly like the
native `set --generate` -- so it takes effect only once `encryption-key encryption true` runs in
this or a later commit. The verification side (decrypting a ciphertext, reading
the raw key file's `active_key`/`candidate_key` material) has no nhcli surface --
nhcli has nothing that reads key material back -- so those checks still go
straight through `master_key_manager`, the same as the reference test. The
`enabled` boolean is additionally cross-checked through nhcli's own operational
counterpart, `show encryption-key status`, so both the config-mode write path and the
oper-mode read path are exercised.

master-key-manager test, run through nhcli:

    1. Module setup: if a master key file from an earlier run exists, turn encryption off and
       remove the file. Select a BGP peering with a cEOS peer and clear any BGP password left on
       it, then keep copies of /etc/sonic/config_db.json and the checkpoint store and take a GCU
       checkpoint of the running config. Each case's reset and the module teardown clear the BGP
       password on both sides, turn encryption off, remove the key file, put the saved
       config_db.json back and roll back to the checkpoint (falling back to config reload of that
       file); the teardown also puts the checkpoint store back, which drops every checkpoint the
       module's nhcli commits took.

    2. Set up BGP peer MD5 password on both DUT and cEOS peer, then restart BGP

    Verification:
        - Verify BGP peering is Established

    3. Run "nhcli -f" with "encryption-key generate" + "commit"

    Verification:
        - Verify /host/security_cipher/master_encryption_key permission is correct such that only
          root can read/write
        - Verify the content of this file: a generated key (key A, 32 lowercase hex characters) is
          staged as the candidate key, no active key yet, encryption disabled

    4. Run "nhcli -f" with "encryption-key encryption true" + "commit"

    Verification:
        - "master-key-manager status" (and nhcli's own "show encryption-key status") shows BGP master
          key encryption enabled
        - Dump CONFIG DB json. Verify that auth_password is encrypted. Use "master-key-manager
          decrypt" to decrypt it and verify the decrypted auth_password is the same as the
          password set in step 2.
        - Restart BGP. Verify BGP peering is re-established

    5. Run "nhcli -f" with "encryption-key encryption false" + "commit"

    Verification:
        - Dump CONFIG DB json. Verify that auth_password is decrypted in clear text (same as the
          password set in step 2), and that /etc/sonic/config_db.json holds the same plaintext
        - "master-key-manager status" (and nhcli's "show encryption-key status") shows BGP master key
          encryption disabled
        - Restart BGP. Verify BGP peering is re-established

    6. Run "nhcli -f" with "encryption-key encryption true" + "commit"

    Verification:
        - Dump CONFIG DB json. Verify auth_password is encrypted again and decrypts to the
          password set in step 2
        - Restart BGP. Verify BGP peering re-established

    7. Run "nhcli -f" with "encryption-key generate" + "commit"

    Verification:
        - Restart BGP. Verify BGP peering re-established
        - Verify content of /host/security_cipher/master_encryption_key: key A is still the active
          key and a second generated key (key B, different from key A) is staged as the candidate
          key, encryption still enabled
        - Dump CONFIG DB json. Verify auth_password is still encrypted with the previously active
          key (key A) -- "encryption-key generate" alone does not re-encrypt anything, only
          "encryption-key encryption true" does. Use "master-key-manager decrypt" on the json and
          verify auth_password is the same as saved in step 2.

    8. Run "nhcli -f" with "encryption-key encryption false" + "commit"

    Verification:
        - Verify the same as step 5: CONFIG DB and /etc/sonic/config_db.json hold the plaintext
          auth_password, and both status reads report encryption disabled. Additionally verify
          key B is still staged as the candidate key after deactivation

    9. Run "nhcli -f" with "encryption-key encryption true" + "commit"

    Verification:
        - This time rotates to the key B candidate staged in step 7: the key file's active key is
          key B and no candidate is left. Verify CONFIG DB now has auth_password re-encrypted
          (ciphertext differs from steps 6/7's), still decrypting to the same plaintext password
          saved in step 2.
        - Restart BGP. Verify BGP peering re-established

    10. Run "nhcli -f" with "encryption-key generate" + "commit", followed by "encryption-key
        encryption true" + "commit"

    Verification:
        - Verify the active key in /host/security_cipher/master_encryption_key is now a third
          generated key (32 lowercase hex characters, different from both key A and key B)
        - Restart BGP. Verify BGP peering re-established

The whole flow above is exercised twice per address family (ipv4/ipv6): once with the password on
the BGP_NEIGHBOR entry, once on the BGP_PEER_GROUP entry, since either can hold auth_password and
both are expected to be encrypted.

test_master_key_nhcli_base64_shaped_password (NOS-21345) writes passwords made only of base64
characters, length a multiple of 4, once on a dummy neighbor and once on a dummy peer group. Every
write must succeed and leave CONFIG DB holding ciphertext that decrypts to the password; every
nhcli commit must leave the same in the saved config.

    1. Generate and activate a key.
    2. Create the admin-down dummy entry with a 56-character password.
    3. Commit a 60-character password.
    4. Commit a 64-character password, a fixed `openssl rand -base64 48` output.
    5. Set the 60-character password again with `config apply-patch`, which must leave the saved
       config unchanged.

test_master_key_nhcli_commit_contract (ipv4 neighbor only) covers the parts of nhcli's commit
contract that only a real device can show:

    a. "encryption-key encryption true" with no key staged and encryption off is refused before
       anything is applied; the key file and CONFIG DB are untouched. A typed key
       ("encryption-key set <value>", "encryption-key set generate") is refused with the usage and
       never echoed, and so is the abbreviation "encryption-key gen"; none of them stages anything.
    b. "commit test" names the pending operation and neither runs nor clears it: "show | compare"
       still names it afterwards.
    c. "encryption-key generate" + "encryption-key encryption true" in one commit activates the
       generated key (the key is staged before encryption is toggled).
    d. After an nhcli activate, /etc/sonic/config_db.json holds the encrypted auth_password, a
       following "nhcli -f" run WITHOUT --on-drift sees no running-vs-saved drift, and a new
       auto-checkpoint was taken. (After a deactivate, test_master_key_manager_nhcli step 5 checks
       the saved plaintext.)
    e. "commit confirmed" is refused while encryption-key operations are pending.
    f. A failing "-f" line never echoes the typed key.
    g. Staged encryption-key work survives the session rebuild "enable experimental" triggers.
    h. "show encryption-key status" works for the unprivileged login user, "| json" returns the
       status as an object, and the Protected Fields section lists the registered BGP_NEIGHBOR
       auth_password.
    i. No record in auth.log* / syslog* carries the key typed into the refused line in (a), and the
       search is confirmed to have run.

test_master_key_nhcli_rollback (ipv4 neighbor only) covers rollback to a checkpoint saved while
encryption was activated. A checkpoint whose passwords are encrypted with a key the key file no
longer holds is never written without an operator's yes: an interactive session warns in the
confirmation prompt, and `nhcli -f`, which has nobody to ask, is refused:

    1. Set the BGP password on both sides, then generate and activate key A.
    2. Name the checkpoint the activation took; it holds the password encrypted with key A.
    3. Deactivate (key A stays the candidate), activate again, and roll back: the rollback applies,
       the password decrypts to the one set in step 1, and BGP re-establishes.
    4. Rotate to a generated key B, which retires key A, drop key A from the key file's retired keys
       (as when it ages out of that history), and roll back in an interactive session: the prompt
       warns that the key file does not hold the key, and a yes is refused, changes nothing and
       does not reset the BGP session.
    4b. Roll back again through `nhcli -f`: the rollback is refused before anything is applied,
       naming the password the key file has no key for among the secrets it refuses, the password is
       still key B's, and the BGP session is not reset.

test_master_key_nhcli_config_load (NOS-21337, ipv4 neighbor only) covers loading a config whose
passwords are not stored the way the key file says. Each encrypted password names its key:

    1. Set a plaintext password, then generate and activate a key through nhcli. The running and
       the saved config both hold the password encrypted with that key.
    2. With the key file unreadable, a GCU password write is refused and the stored ciphertext is
       unchanged, `master-key-manager check-config` exits 1, reporting that the key file cannot be
       read, and `config load` of the saved config is refused and changes nothing. The key file's
       mode is put back.
    2b. `config load` of the saved config, encrypted with the active key, does not change the
       password.
    2c. A GCU write of the password under a key id the key file does not hold is refused, naming
       that key id, and the stored ciphertext is unchanged.
    3. `config load` of a copy of the saved config with the password in clear encrypts the password.
    4. After an nhcli deactivate (the retired key stays the candidate), `config load` of the config
       saved in step 1 decrypts the password.
    4b. With encryption still off, `config load` of a config saved in clear does not change the
       password.
    5. `config load` of a config whose password names a key the key file does not hold is refused
       and changes nothing. With `--ignore-encryption-mismatch` it loads the password as stored and
       logs a warning.
    6. With the key file unreadable again, an `nhcli -f` password commit is refused and changes
       nothing. The case ends with the module's reset, and waits for the BGP session that step 1's
       DUT-only password took down.

test_master_key_nhcli_config_load_cold_boot (NOS-21337, ipv4 neighbor only) covers the cold-boot
load in docker_image_ctl.j2, which passes /etc/sonic/config_db.json through
`master-key-manager check-config` before loading it:

    1. Set a plaintext password, then generate and activate a key through nhcli.
    2. Save a copy of the config with the password in clear and cold boot: CONFIG_DB holds the
       password encrypted under the active key, while config_db.json on disk is unchanged and no
       checked copy is left in /tmp.
    3. Save the encrypted config back, make the key file unreadable and cold boot: with nobody to
       ask, the config is loaded as stored, so CONFIG_DB holds the stored ciphertext, and syslog
       records why. The key file's mode is put back and the case ends with the module's reset.

test_master_key_nhcli_stale_key_restore (ipv4 neighbor only) covers restoring an older key file
after a rotation, which leaves the stored passwords encrypted under a key the file no longer holds:

    1. Set the BGP password on both sides, generate and activate key A, and keep a copy of the key
       file.
    2. Rotate to a generated key B and keep a copy of that key file too. Both "master-key-manager
       status --verify" and "show encryption-key status" report no undecryptable field.
    3. Put the key A copy back: the password no longer decrypts, and both still report encryption
       enabled but also count every registered secret in CONFIG_DB as undecryptable: the password,
       and any other one present, such as the SNMP_COMMUNITY row key of the deployed config.
    4. Put the key B copy back: the password decrypts again and both report no undecryptable field.

test_master_key_nhcli_rollback_across_key_change (ipv4 neighbor only, NOS-19588) covers rollback to a
checkpoint saved under a key that is no longer active:

    1. Set the BGP password on both sides, then generate and activate key A, name the checkpoint
       the activation took, and `config save` a copy of the config; both hold the password
       encrypted with key A.
    2. Rotate to a generated key B, which leaves key A in neither key slot.
    3. Roll back: the rollback applies, the password is encrypted with key B and decrypts to the one
       set in step 1, and the live BGP session is not reset.
    3b. Put the copy saved in step 1 back as config_db.json and `config reload`: the password is
       encrypted with key B, and BGP re-establishes.
    4. Deactivate and roll back again: the rollback applies, the password is stored as plaintext,
       and BGP re-establishes.

test_master_key_nhcli_key_file_owner (NOS-21385) follows the ticket's trigger: an operator backs up
the key file as the login user and puts it back with `sudo mv`, which keeps that user as its owner.
A dummy admin-down neighbor holds the password, so no BGP session is involved.

    1. Generate and activate a key through nhcli; the key file is root-owned 0600. Commit a password
       on the dummy neighbor; CONFIG DB holds ciphertext that decrypts to it.
    2. As the login user, copy the key file to the home directory with umask 077 and `sudo mv` it
       back: the key file is now 0600 and owned by the login user.
    3. `master-key-manager encrypt` fails, and its error names the owner it found.
    4. A password write on the dummy neighbor is refused on both write paths, a `config apply-patch`
       and an nhcli commit, and the stored ciphertext is unchanged.
    5. After `chown root:root` the key file is used again: the stored ciphertext decrypts to the
       password, and the `config apply-patch` of step 4 now stores the new password encrypted.

test_master_key_nhcli_password_not_logged (BGP_NEIGHBOR and BGP_PEER_GROUP) follows the NOS-21309
repro: with encryption on, an nhcli commit of an auth-password must not put the plaintext anywhere
syslog reaches. A dummy admin-down neighbor (or peer group) is enough; no BGP session is needed.

    1. Generate and activate a key through nhcli; "show encryption-key status" reports Encryption
       true.
    2. Add the PTF as a syslog server and capture the UDP stream rsyslog forwards to it, then
       commit "set routing bgp neighbor default 10.35.99.9 asn 65099", "... admin-status down",
       "... auth-password <password>" (peer group: "set routing bgp peer-group default <name>
       admin-status down", "... auth-password <password>"). The password is new for each case,
       so a leak in one case cannot fail the other. The commit's own output, which streams GCU's
       console copy of its log lines, does not hold the plaintext.
    3. CONFIG DB holds ciphertext that decrypts to the password, and /etc/sonic/config_db.json does
       not hold the plaintext.
    4. The GCU "Patch Applier" lines for the commit are in syslog with auth_password logged as
       "<redacted>", and no /var/log/syslog* or /var/log/auth.log* generation holds the plaintext.
    5. The captured remote syslog stream carries the GCU lines but not the plaintext.
    6. No syslog* or auth.log* member of a root-made "nhcli techsupport" bundle holds the plaintext.

test_master_key_gcu_password_not_logged covers `config apply-patch`, the GCU path nhcli does not
take, on the same dummy neighbor with encryption on:

    1. `config apply-patch --dry-run` of a patch adding the neighbor with an auth_password prints
       the change with the password as "<redacted>" and never the plaintext.
    2. A patch that adds it and then fails a `test` op on its auth_password is refused, and the
       error the command prints shows "<redacted>", not the plaintext.
    3. `config apply-patch` of the adding patch stores ciphertext, and its output, /var/log/syslog*
       and /var/log/auth.log* hold no plaintext.

frr.conf, native generate_dump and checkpoints taken while encryption was off are out of scope: the
GCU log redaction does not change them.
"""

logger = logging.getLogger(__name__)

# The traditional (bgpcfgd) variant is skipped in tests_mark_conditions.yaml, as the reference
# test's is: under bgpcfgd BGP_NEIGHBOR is keyed without a VRF and holds no peer groups.
pytestmark = [
    pytest.mark.topology("t1"),
]

# Typed only into an `encryption-key set` line, which nhcli must refuse, and unique per run, so a
# log record of it can only come from this run.
TYPED_KEY = "my_master_key_{}".format(uuid.uuid4().hex[:8])
BGP_PASSWORD = "my_password"
# NOS-21345: 56, 60 and 64 base64 characters. The last is one fixed `openssl rand -base64 48`
# output, so every run tests the same value.
BASE64_SHAPED_PASSWORDS = ["Q" * 56, "Q" * 60, "FuFd76Wf7HmuVCorSUm1J9WoNVJtAC/AE9j7eDsFpCwOsDbvLBG6TXOcYn92BPWN"]
# How long, and how often, to watch a live BGP session for a reset after a CONFIG_DB write.
SESSION_SETTLE_TIMEOUT = 20
SESSION_SETTLE_INTERVAL = 2

# What the key file must hold after `encryption-key generate`: 32 lowercase hex characters.
GENERATED_KEY_RE = re.compile(r"^[0-9a-f]{32}$")

NHCLI_BIN = "/usr/bin/nhcli"
NHCLI_BATCH_FILE = "/tmp/master_key_nhcli_batch.cfg"
NHCLI_PROBE_FILE = "/tmp/master_key_nhcli_probe.cfg"
# Copies taken at module setup and put back by the cleanup; on /host, since a cold boot clears /tmp.
SAVED_CONFIG_DB_BACKUP = "/host/master_key_nhcli_config_db.json"
CHECKPOINT_DIR_BACKUP = "/host/master_key_nhcli_checkpoints"
# Key file copies of test_master_key_nhcli_stale_key_restore; on /tmp, so key material does not survive a reboot.
KEY_FILE_COPY = "/tmp/master_key_nhcli_key_{}"

# The Encryption property in `show encryption-key status` output.
NHCLI_ENABLED_RE = re.compile(r"Encryption:\s*(true|false)", re.IGNORECASE)

SAVED_CONFIG_DB = "/etc/sonic/config_db.json"
CONFIG_LOAD_FILE = "/tmp/master_key_nhcli_config_load.json"
IGNORE_MISMATCH = "--ignore-encryption-mismatch"
KEY_A_CONFIG_DB = "/tmp/master_key_nhcli_key_a_config_db.json"
NHCLI_INTERACTIVE_SCRIPT = "/tmp/master_key_nhcli_interactive.py"
CHECKPOINT_DIR = "/etc/sonic/checkpoints"
# Typed only into lines that must fail, so it never becomes a real key.
ECHO_CANARY = "EchoCanaryK3y"

# Unique per run, so a log record of it can only come from this run.
LEAK_NEIGHBOR = "10.35.99.9"
LEAK_NEIGHBOR_ASN = "65099"
LEAK_PEER_GROUP = "LEAK_PROBE_PG"
# What GCU must log in place of a registered secret field.
REDACTED = "<redacted>"
# Long enough for the nhcli commit; the capture is stopped as soon as the commit's lines are logged.
SYSLOG_CAPTURE_SECONDS = 300
TECHSUPPORT_OUT = "/tmp/master_key_nhcli_ts"
GCU_PATCH_FILE = "/tmp/master_key_gcu_patch.json"
TECHSUPPORT_EXTRACT = "/tmp/master_key_nhcli_ts_extract"
# test_master_key_nhcli_key_file_owner's copy of the key file, in the login user's home directory.
KEY_FILE_BACKUP = "master_encryption_key.bak"


@pytest.fixture(autouse=True)
def ignore_expected_loganalyzer_exceptions(duthosts, loganalyzer):
    """Ignore recurring ASIC sensor poller state messages unrelated to this test."""
    if loganalyzer:
        ignore_regex = [
            r".*ERR swss\d*#orchagent: :- doCfgSensorsTableTask: ASIC sensors : unsupported*",
            r".*ERR swss\d*#orchagent: :- doTask: ASIC sensors : failed to get SAI_SWITCH_ATTR_MAX_TEMP.*",
            r".*ERR swss\d*#orchagent: :- wait: zmq_poll timed out for: getresponse.*",
            r".*SAI_API_SWITCH:.*Get TAM ST Stats capabilities failed with error.*",
            r".*ERR syncd#syncd: .*SAI_API_.*:.*",
            # config reload races mgmtd for the FRR datastore lock (NOS-21087).
            r".*ERR bgp\d*#mgmtd\[\d+\]: .*Locking for DS \d+ failed, Err: 'Lock already taken on datastore.*",
            r".*ERR monit.*chrony.+not running.*",
            # test_master_key_nhcli_config_load provokes these on purpose.
            r".*ERR .*Secret fields cannot be matched to the master key file.*",
            r".*ERR .*Could not look for passwords the master key file has no key for.*",
            r".*ERR .*which the master key file does not hold.*",
            r".*ERR .*was not written: master key file.*",
            r".*ERR .*Refusing to write a password.*",
            # test_master_key_nhcli_key_file_owner provokes this on purpose.
            r".*ERR .*Master key file .* owner error.*",
            # A daily timer at midnight UTC; unrelated to the test.
            r".*ERR systemd\[1\]: Failed to start set-epoch\.service.*",
        ] + RELP_RECONNECT_IGNORE_REGEX
        # config reload restarts syncd/swss; the VS SAI logs these on every start.
        vs_ignore_regex = [
            r".*ERR syncd#syncd: :- sai_api_query: Invalid API type.*",
            r".*ERR swss\d*#orchagent: :- queryNextHopGroupTypeListEnumCapabilities: Failed to get attribute.*",
        ]

        for duthost in duthosts:
            if duthost.hostname in loganalyzer:
                loganalyzer[duthost.hostname].ignore_regex.extend(ignore_regex)
                if duthost.facts["asic_type"] == "vs":
                    loganalyzer[duthost.hostname].ignore_regex.extend(vs_ignore_regex)

    yield


def _skip(reason):
    """Skip, and say so at WARNING as well, so a quietly-skipped module is
    still legible in the log the run already captures."""
    logger.warning("SKIPPING %s: %s", __name__, reason)
    pytest.skip(reason)


def _nhcli_run_script(dut_host, lines, on_drift="save"):
    """Run `lines` through `nhcli -f` as they are (no `commit` appended) and
    return the raw result. `on_drift=None` leaves the flag off, so the run
    refuses if the running config differs from the saved config_db.json.

    The script can hold a typed master key, so it is written 0600 and removed
    as soon as the run ends."""
    body = "\n".join(lines) + "\n"
    dut_host.copy(content=body, dest=NHCLI_BATCH_FILE, mode="0600")
    drift = " --on-drift {}".format(on_drift) if on_drift else ""
    try:
        return dut_host.shell(
            "sudo {} -f {}{}".format(NHCLI_BIN, NHCLI_BATCH_FILE, drift),
            module_ignore_errors=True,
        )
    finally:
        dut_host.shell("sudo rm -f " + NHCLI_BATCH_FILE, module_ignore_errors=True)


def _nhcli_master_key_apply(dut_host, lines, what):
    """Run an encryption-key config-mode command through `nhcli -f`, always
    ending in an explicit `commit` -- nhcli never auto-commits.

    `--on-drift save` reconciles nhcli's entry-time running-vs-saved-config
    drift guard by persisting the running configuration as the new baseline,
    rather than refusing the run: the BGP password this test's setup step
    applies goes through the generic config updater directly, which may
    leave the running configuration ahead of what was last saved to
    /etc/sonic/config_db.json, and that is not the drift this test cares
    about.
    """
    body = "\n".join(list(lines) + ["commit"]) + "\n"
    result = _nhcli_run_script(dut_host, list(lines) + ["commit"])
    pytest_assert(
        result["rc"] == 0,
        "{} failed (rc={}).\nbatch:\n{}\nstdout:\n{}\nstderr:\n{}".format(
            what, result["rc"], body, result["stdout"], result["stderr"],
        ),
    )
    return result


def nhcli_set_random_master_key(dut_host):
    """nhcli equivalent of `master-key-manager set --generate`: stage a generated
    candidate key. Does not activate encryption -- the same "set alone changes
    nothing until activate runs" contract the native tool documents. The
    generated key never passes through nhcli's own argv or output --
    `master-key-manager` picks it itself."""
    _nhcli_master_key_apply(
        dut_host, ["encryption-key generate"], "nhcli `encryption-key generate`",
    )


def read_key_file(dut_host):
    """The key file's JSON. nhcli never shows a key, so the file is the only place to learn which
    one is staged or active."""
    content = load_json_file(dut_host, MASTER_KEY_FILE)
    pytest_assert(content is not None, "{} is missing or unreadable".format(MASTER_KEY_FILE))
    return content


def _generated_key(content, slot):
    entry = content.get(slot)
    pytest_assert(entry is not None, "no {} in the key file: {}".format(slot, content))
    key = entry["master_key"]
    pytest_assert(GENERATED_KEY_RE.match(key) is not None,
                  "{} {!r} is not 32 lowercase hex characters".format(slot, key))
    return key


def staged_candidate_key(content):
    """The candidate key in the parsed key file `content`, checked to be a generated one."""
    return _generated_key(content, "candidate_key")


def active_key(content):
    """The active key in the parsed key file `content`, checked to be a generated one."""
    return _generated_key(content, "active_key")


def set_password_and_activate_key(dut_host, test_peerings, peering):
    """Set BGP_PASSWORD on both sides of `peering`, then generate and activate a key; return it."""
    with dut_host.sonic_config_mode():
        result = dut_host.bgp_set_peer_password(test_peerings.dut_asn, peering.eos_peer_addr, BGP_PASSWORD)
        pytest_assert(result.get("rc", 0) == 0, "Failed to set DUT-side BGP password: {}".format(result))
    peering.eos_device.bgp_set_peer_password(peering.eos_asn, peering.dut_peer_addr, BGP_PASSWORD)
    restart_bgp_and_wait_established(dut_host, peering.eos_device, peering.eos_peer_addr)
    _nhcli_master_key_apply(
        dut_host,
        ["encryption-key generate", "encryption-key encryption true"],
        "nhcli `encryption-key generate` + `encryption-key encryption true`",
    )
    return active_key(read_key_file(dut_host))


def retired_keys(content):
    """The retired keys in the parsed key file `content`, newest first."""
    return [r["key"]["master_key"] for r in content.get("retired_keys", [])]


def forget_retired_keys(dut_host):
    """Drop the key file's retired keys, as when they have aged out of its history. Writes without
    MASTER_KEY_LOCK_FILE: nothing else touches the key file while the test runs."""
    content = read_key_file(dut_host)
    pytest_assert(content.get("retired_keys"), "the key file has no retired keys to drop: {}".format(content))
    content["retired_keys"] = []
    dut_host.copy(content=json.dumps(content), dest=MASTER_KEY_FILE, mode="0600")


def nhcli_activate_encryption(dut_host):
    """nhcli equivalent of `master-key-manager activate`."""
    _nhcli_master_key_apply(
        dut_host, ["encryption-key encryption true"], "nhcli `encryption-key encryption true`",
    )


def nhcli_deactivate_encryption(dut_host):
    """nhcli equivalent of `master-key-manager deactivate`."""
    _nhcli_master_key_apply(
        dut_host, ["encryption-key encryption false"], "nhcli `encryption-key encryption false`",
    )


def nhcli_master_key_enabled(dut_host):
    """Read whether encryption is enabled through nhcli's own
    operational counterpart, `show encryption-key status` -- the read-side
    equivalent of the `encryption-key ...` write side exercised above, run
    outside config mode via `nhcli -c` the same way any other one-shot
    `show` command is."""
    result = dut_host.shell(
        'sudo {} -c "show encryption-key status"'.format(NHCLI_BIN), module_ignore_errors=True,
    )
    pytest_assert(
        result["rc"] == 0,
        "nhcli `show encryption-key status` failed (rc={}).\nstdout:\n{}\nstderr:\n{}".format(
            result["rc"], result["stdout"], result["stderr"],
        ),
    )
    match = NHCLI_ENABLED_RE.search(result["stdout"])
    pytest_assert(
        match is not None,
        "could not find an 'Encryption:' property in nhcli's output:\n{}".format(result["stdout"]),
    )
    return match.group(1).lower() == "true"


def nhcli_encryption_key_status_json(dut_host, as_login_user=False):
    """`show encryption-key status | json`, as an object."""
    command = '{} -c "show encryption-key status | json"'.format(NHCLI_BIN)
    result = dut_host.shell(_as_login_user(command) if as_login_user else "sudo " + command,
                            module_ignore_errors=True)
    pytest_assert(result["rc"] == 0, _output(result))
    status_json = json.loads(result["stdout"])
    pytest_assert(isinstance(status_json, dict), "| json must return an object:\n{}".format(result["stdout"]))
    return status_json


def _nhcli_probe(dut_host, body):
    """Run `body` through `nhcli -f` and return the result and its combined output. Every probe ends
    in `discard`, not `commit`, so a working nhcli leaves nothing pending and nothing applied."""
    dut_host.copy(content=body, dest=NHCLI_PROBE_FILE)
    try:
        result = dut_host.shell(
            "sudo {} -f {} --on-drift save".format(NHCLI_BIN, NHCLI_PROBE_FILE),
            module_ignore_errors=True,
        )
    finally:
        dut_host.shell("rm -f " + NHCLI_PROBE_FILE, module_ignore_errors=True)
    return result, result["stdout"] + result["stderr"]


def _skip_unless_nhcli_supports_master_key(dut_host):
    """Skip unless this image's nhcli has the `encryption-key` config-mode command.

    An nhcli that rejects `encryption-key` with "Unknown command" skips the module, unless it still
    has the feature under its pre-rename verb `master-key`: that nhcli fails the module instead, so
    an image that missed the rename reports FAILED rather than quietly skipping. On an nhcli that
    accepts `encryption-key`, a failed probe run or a `show | compare` that does not name the staged
    operation fails the module too, including a regression that answers `generate` with the usage.
    """
    if dut_host.shell("test -x " + NHCLI_BIN, module_ignore_errors=True)["rc"] != 0:
        _skip("{} is not present on this image".format(NHCLI_BIN))

    probe, output = _nhcli_probe(dut_host, "encryption-key generate\nshow | compare\ndiscard\n")
    if "Unknown command" in output:
        old, old_output = _nhcli_probe(dut_host, "master-key generate\nshow | compare\ndiscard\n")
        pytest_assert(
            "Unknown command" in old_output,
            "{} on this image still has the encryption-key feature under its old `master-key` verb; "
            "this test needs an nhcli with the `encryption-key` rename (rc={}).\nstdout:\n{}\nstderr:\n{}".format(
                NHCLI_BIN, old["rc"], old["stdout"], old["stderr"],
            ),
        )
        _skip(
            "{} on this image does not have the `encryption-key` config-mode command "
            "(rc={}).\nstdout:\n{}\nstderr:\n{}".format(
                NHCLI_BIN, probe["rc"], probe["stdout"], probe["stderr"],
            )
        )
    pytest_assert(
        probe["rc"] == 0 and "Staged encryption-key operations" in output,
        "nhcli `encryption-key generate` / `show | compare` probe: expected rc 0 and the staged-work note "
        "(rc={}).\nstdout:\n{}\nstderr:\n{}".format(probe["rc"], probe["stdout"], probe["stderr"]),
    )


def get_saved_bgp_peer_password(dut_host, peer, path=SAVED_CONFIG_DB):
    """auth_password as persisted in /etc/sonic/config_db.json (or another file in
    its format, such as a checkpoint), not as live in Redis: what a reload,
    reboot or rollback would bring back."""
    table_name = "BGP_NEIGHBOR" if is_ip_address(peer) else "BGP_PEER_GROUP"
    saved = load_json_file(dut_host, path)
    if saved is None:
        return None
    return saved.get(table_name, {}).get("default|{}".format(peer), {}).get("auth_password")


def checkpoint_names(dut_host):
    """Names under nhcli's checkpoint store. Compared as a set, so a new checkpoint shows up even
    when an older one was removed at the same time and the count did not change."""
    result = dut_host.shell("sudo ls -1 {} 2>/dev/null".format(CHECKPOINT_DIR), module_ignore_errors=True)
    return set(result["stdout"].split())


def clear_dut_passwords(dut_host, dut_asn, peering):
    """Remove auth_password from the test peering's BGP_NEIGHBOR and BGP_PEER_GROUP entries, both
    families, in the running config, and check that it is gone."""
    peers = [p for p in (peering.eos_peer_addr, peering.eos_peer_addr_v6,
                         peering.dut_peer_group, peering.dut_peer_group_v6) if p]
    with dut_host.sonic_config_mode():
        for peer in peers:
            dut_host.bgp_no_peer_password(dut_asn, peer)
    left = [p for p in peers if dut_host.bgp_get_peer_password(p) is not None]
    pytest_assert(not left, "auth_password still set on {} after bgp_no_peer_password".format(left))
    assert_no_password_patch_files(dut_host)


def assert_no_password_patch_files(dut_host):
    """SonicHost.config_apply writes each JSON patch, BGP password included, to a `mktemp` file in
    /tmp; check that none is left holding the test password. Only regular files are searched; no
    such file at all is the same as no match."""
    assert_text_absent(
        dut_host, BGP_PASSWORD,
        "f=$(find /tmp -maxdepth 1 -type f -name 'tmp.*'); [ -z \"$f\" ] && exit 1; sudo grep -qFf {pattern} $f",
        "the patch files in /tmp", "the BGP password")


def remove_password_patch_files(dut_host):
    removed = run_search(
        dut_host, BGP_PASSWORD,
        "sudo grep -sd skip -D skip -lZFf {pattern} /tmp/tmp.* | sudo xargs -0r rm -fv --")["stdout_lines"]
    if removed:
        logger.warning("An earlier run left the BGP password in /tmp: %s", removed)


def clear_eos_passwords(peering):
    """Clear the EOS-side password for both address families: leaving either set would leave that
    peering MD5-mismatched and down for the rest of the module, with nothing asserting on it."""
    peering.eos_device.bgp_no_peer_password(peering.eos_asn, peering.dut_peer_addr)
    peering.eos_device.bgp_no_peer_password(peering.eos_asn, peering.dut_peer_addr_v6)


def back_up_saved_state(dut_host):
    """Keep /etc/sonic/config_db.json and the checkpoint store as they are before the module runs:
    the module's nhcli runs write to both."""
    dut_host.shell("sudo cp -p {} {}".format(SAVED_CONFIG_DB, SAVED_CONFIG_DB_BACKUP))
    dut_host.shell("sudo rm -rf {0} && sudo mkdir -p {1} && sudo cp -a {1} {0}".format(
        CHECKPOINT_DIR_BACKUP, CHECKPOINT_DIR))


def restore_saved_config(dut_host):
    """Put back the config_db.json kept at module setup, so neither the saved config nor a
    `config reload` fallback carries what the test wrote."""
    dut_host.shell("sudo cp -p {} {}".format(SAVED_CONFIG_DB_BACKUP, SAVED_CONFIG_DB))


def restore_checkpoint_dir(dut_host):
    """Put back the checkpoint store kept at module setup: drops every checkpoint the module's nhcli
    commits took (several hold the test's BGP password) and returns any the auto-checkpoint budget
    purged."""
    dut_host.shell("sudo rm -rf {0} && sudo cp -a {1} {0}".format(CHECKPOINT_DIR, CHECKPOINT_DIR_BACKUP))


def restore_saved_state(dut_host, rollback):
    """Put back what back_up_saved_state kept, and remove the module's files from /tmp. With
    `rollback`, the running config is first rolled back to the module-start GCU checkpoint (falling
    back to `config reload` of the restored config_db.json). That checkpoint was taken after the
    backup, so restoring the checkpoint store also removes it.

    The checkpoint store and the /tmp copies are restored and removed even when an earlier step
    fails: several checkpoints the module's commits took hold the test's BGP password."""
    try:
        # The saved config goes back first, so a rollback that falls back to `config reload` loads
        # the pre-module file rather than one the test wrote.
        restore_saved_config(dut_host)
        if rollback:
            rollback_or_reload(dut_host, fail_on_rollback_error=False)
    finally:
        try:
            restore_checkpoint_dir(dut_host)
        finally:
            dut_host.shell("sudo rm -rf {} {} {} {} {} {}* {} {}".format(
                NHCLI_BATCH_FILE, NHCLI_PROBE_FILE, SECRET_PATTERN_FILE, SAVED_CONFIG_DB_BACKUP,
                CHECKPOINT_DIR_BACKUP, TECHSUPPORT_OUT, TECHSUPPORT_EXTRACT, KEY_FILE_COPY.format("*")),
                module_ignore_errors=True)


def reset_master_key_state(dut_host, dut_asn, peering):
    """No master key, no encryption, no auth_password on either side: the module-start state."""
    clear_dut_passwords(dut_host, dut_asn, peering)
    disable_encryption(dut_host)
    restore_saved_config(dut_host)
    rollback_or_reload(dut_host)
    clear_eos_passwords(peering)


def log_step(n, msg):
    logger.info(f"Step {n}: {msg}")


def bgp_session_counters(dut_host, remote_addr):
    """(state, sessions established so far) for `remote_addr` in the DUT's FRR."""
    out = dut_host.shell("vtysh -c 'show bgp neighbors {} json'".format(remote_addr),
                         module_ignore_errors=True)["stdout"]
    try:
        neighbors = json.loads(out)
    except ValueError:
        return None, None
    # Keyed by FRR's spelling of the address, which can differ from bgp_facts' for IPv6.
    nbr = neighbors.get(remote_addr) or (next(iter(neighbors.values())) if len(neighbors) == 1 else {})
    return nbr.get("bgpState"), nbr.get("connectionsEstablished")


def assert_session_not_reset(dut_host, remote_addr, sessions_before, what):
    """Fail if the session to `remote_addr` leaves Established or re-establishes within
    SESSION_SETTLE_TIMEOUT seconds: FRR reacts to a CONFIG_DB write asynchronously, so one read right
    after `what` proves nothing."""
    pytest_assert(sessions_before is not None, "no FRR neighbor counters for {}".format(remote_addr))
    sampled = []

    def _reset():
        state, count = bgp_session_counters(dut_host, remote_addr)
        if count is None:
            return False
        sampled.append(count)
        return state != "Established" or count != sessions_before

    reset = wait_until(SESSION_SETTLE_TIMEOUT, SESSION_SETTLE_INTERVAL, 0, _reset)
    pytest_assert(sampled, "no usable FRR counters for {} over {}s".format(remote_addr, SESSION_SETTLE_TIMEOUT))
    pytest_assert(not reset,
                  "{} reset BGP neighbor {}: {}".format(what, remote_addr, bgp_session_counters(dut_host, remote_addr)))


def restart_bgp_and_wait_established(dut_host, eos_dev, remote_addr):
    """Reset the session from the cEOS side and wait for a new one to establish. Waiting for the
    established-session count to go up, not just for state Established, keeps a session the DUT has
    not yet torn down from passing: the new session is what proves the MD5 keys still agree."""
    _, before = bgp_session_counters(dut_host, remote_addr)
    pytest_assert(before is not None, "no FRR neighbor counters for {}".format(remote_addr))
    eos_dev.bgp_restart_all()

    def _reestablished():
        state, count = bgp_session_counters(dut_host, remote_addr)
        return state == "Established" and count is not None and count > before

    pytest_assert(
        wait_until(60, 2, 0, _reestablished),
        "BGP neighbor {} did not re-establish within 60s after the reset".format(remote_addr)
    )


@pytest.fixture(scope="module", autouse=True)
def setup(duthosts, rand_one_dut_hostname, tbinfo, nbrhosts, frr_config_mode):
    # Requested so setup runs after the FRR config mode switch, and records the state it restores
    # in the mode the tests run in.
    log_step(1, "Module setup: clear state left by an earlier run, select a BGP peering with a cEOS "
                "peer, keep the saved config and checkpoints, checkpoint the running config")

    dut_host = duthosts[rand_one_dut_hostname]
    # A run killed with test_master_key_nhcli_stale_key_restore's key A in place left a key file that
    # cannot decrypt CONFIG_DB; key B can, so it goes back before the deactivate below.
    restore_key_b_copy(dut_host)
    # Before anything is recorded, so the checkpoint cannot hold ciphertext a crashed earlier run left
    # under a key that is about to be removed.
    if master_key_state_left(dut_host, MASTER_KEY_FILE):
        if dut_host.is_file_existed(MASTER_KEY_FILE):
            # A run killed in test_master_key_nhcli_key_file_owner before it chowned the key file back
            # left it owned by the login user. master-key-manager cannot load such a file, so status
            # would report encryption off, the deactivate would be skipped, and the key would be deleted
            # while CONFIG DB still holds ciphertext under it.
            dut_host.shell("sudo chown root:root " + MASTER_KEY_FILE)
        disable_encryption(dut_host)
    # A killed earlier run leaves its BGP password in config_db.json (every nhcli commit saves) and
    # its pre-module copies here; put those back so they, not that run's output, become the baseline.
    if dut_host.is_file_existed(SAVED_CONFIG_DB_BACKUP):
        logger.warning("Restoring %s from an earlier run's backup", SAVED_CONFIG_DB)
        restore_saved_config(dut_host)
    if dut_host.shell("sudo test -d " + CHECKPOINT_DIR_BACKUP, module_ignore_errors=True)["rc"] == 0:
        restore_checkpoint_dir(dut_host)
    dut_host.shell("sudo rm -f " + KEY_FILE_COPY.format("*"), module_ignore_errors=True)
    dut_host.shell(_as_login_user("rm -f ~/{}".format(KEY_FILE_BACKUP)), module_ignore_errors=True)
    # test_master_key_nhcli_password_not_logged's dummy entries and its PTF syslog server, should a
    # killed run have left them: the checkpoint below would otherwise keep them as the baseline.
    for key in ("BGP_NEIGHBOR|default|{}".format(LEAK_NEIGHBOR), "BGP_PEER_GROUP|default|{}".format(LEAK_PEER_GROUP)):
        dut_host.shell("sonic-db-cli CONFIG_DB DEL {}".format(shlex.quote(key)), module_ignore_errors=True)
    if dut_host.shell("sonic-db-cli CONFIG_DB EXISTS {}".format(shlex.quote("SYSLOG_SERVER|" + tbinfo["ptf_ip"])),
                      module_ignore_errors=True)["stdout"].strip() == "1":
        logger.warning("Removing syslog server %s left by an earlier run", tbinfo["ptf_ip"])
        dut_host.shell("sudo config syslog del {}".format(tbinfo["ptf_ip"]), module_ignore_errors=True)

    bgp_facts = dut_host.bgp_facts()["ansible_facts"]
    test_peerings = get_test_peerings(dut_host, nbrhosts, bgp_facts, tbinfo)
    if len(test_peerings.peerings) < 1:
        pytest.skip("Not enough peerings for test (need at least 1 EOS neighbors)")
    peering = test_peerings.peerings[0]
    remove_password_patch_files(dut_host)
    clear_dut_passwords(dut_host, test_peerings.dut_asn, peering)
    clear_eos_passwords(peering)

    # Kept before the nhcli probe, whose `nhcli -f --on-drift save` rewrites config_db.json.
    back_up_saved_state(dut_host)
    create_checkpoint(dut_host)
    try:
        _skip_unless_nhcli_supports_master_key(dut_host)
    except BaseException:
        # A skip (or a failure) here ends the fixture before its teardown runs. The probe applied
        # nothing, so there is nothing to roll back.
        restore_saved_state(dut_host, rollback=False)
        raise

    yield test_peerings

    try:
        try:
            clear_dut_passwords(dut_host, test_peerings.dut_asn, peering)
        finally:
            # Even when the passwords could not be cleared: a key file left behind keeps the DUT
            # encrypting for every later module.
            disable_encryption(dut_host)
    finally:
        try:
            # Whatever failed above, the cEOS side must not keep an MD5 password the rolled-back
            # DUT no longer has: that peering would stay down for later modules.
            clear_eos_passwords(peering)
        finally:
            restore_saved_state(dut_host, rollback=True)


@pytest.mark.parametrize("addr_family,use_peer_group", [
    ("ipv4", False),
    ("ipv6", False),
    ("ipv4", True),
    ("ipv6", True),
], ids=["ipv4-neighbor", "ipv6-neighbor", "ipv4-peer_group", "ipv6-peer_group"])
def test_master_key_manager_nhcli(addr_family, use_peer_group, setup):
    test_peerings = setup
    dut_host = test_peerings.duthost
    dut_asn = test_peerings.dut_asn
    peering = test_peerings.peerings[0]

    eos_asn = peering.eos_asn
    eos_dev = peering.eos_device
    dut_addr = peering.dut_peer_addr if addr_family == "ipv4" else peering.dut_peer_addr_v6
    remote_addr = peering.eos_peer_addr if addr_family == "ipv4" else peering.eos_peer_addr_v6

    # Which CONFIG DB entry carries auth_password for this parametrization: the neighbor's own
    # entry (BGP_NEIGHBOR), or the peer group it belongs to (BGP_PEER_GROUP). The BGP session
    # itself is still identified by remote_addr either way -- a peer group is a DUT-side grouping
    # of neighbor config, not a session identity.
    dut_peer = remote_addr
    if use_peer_group:
        dut_peer = peering.dut_peer_group if addr_family == "ipv4" else peering.dut_peer_group_v6

    if master_key_state_left(dut_host, MASTER_KEY_FILE):
        # State left over from a previous parametrized run of this same module-scoped fixture.
        reset_master_key_state(dut_host, dut_asn, peering)

    log_step(2, "Set up initial BGP peering password. Verify BGP peering established")

    with dut_host.sonic_config_mode():
        result = dut_host.bgp_set_peer_password(dut_asn, dut_peer, BGP_PASSWORD)
        pytest_assert(result.get("rc", 0) == 0, "Failed to set DUT-side BGP password: {}".format(result))
    eos_dev.bgp_set_peer_password(eos_asn, dut_addr, BGP_PASSWORD)

    restart_bgp_and_wait_established(dut_host, eos_dev, remote_addr)

    log_step(3, f"nhcli: stage encryption key. Verify {MASTER_KEY_FILE} content")

    # nhcli: encryption-key generate / commit
    nhcli_set_random_master_key(dut_host)
    pytest_assert(is_root_access_only(dut_host, MASTER_KEY_FILE))

    content = read_key_file(dut_host)
    key_a = staged_candidate_key(content)
    pytest_assert(content["key_file"] == "master_encryption_key" and
                  content["active_key"] is None and
                  content["enabled"] is False, content)

    log_step(4, "nhcli: activate encryption. Verify CONFIG DB has encrypted auth_password, then "
                "BGP peering re-established")

    # nhcli: encryption-key encryption true / commit
    nhcli_activate_encryption(dut_host)
    pytest_assert(get_registry_status(dut_host)["enabled"] is True)
    pytest_assert(nhcli_master_key_enabled(dut_host) is True)

    encrypted = dut_host.bgp_get_peer_password(dut_peer)
    pytest_assert(encrypted is not None and encrypted != BGP_PASSWORD)

    # master-key-manager decrypt --string <> -- no nhcli surface, verification stays on the tool.
    decrypted = dut_host.master_key_manager.decrypt_string(encrypted)
    pytest_assert(decrypted == BGP_PASSWORD)

    restart_bgp_and_wait_established(dut_host, eos_dev, remote_addr)

    log_step(5, "nhcli: deactivate encryption. Verify CONFIG DB has clear text auth_password, "
                "then BGP peering re-established")

    # nhcli: encryption-key encryption false / commit
    nhcli_deactivate_encryption(dut_host)
    plain_password = dut_host.bgp_get_peer_password(dut_peer)
    pytest_assert(plain_password == BGP_PASSWORD)
    # A reload must bring back the plaintext too, not the earlier ciphertext.
    pytest_assert(get_saved_bgp_peer_password(dut_host, dut_peer) == BGP_PASSWORD,
                  "{} does not hold the plaintext auth_password after deactivate".format(SAVED_CONFIG_DB))
    pytest_assert(not get_registry_status(dut_host)["enabled"])
    pytest_assert(not nhcli_master_key_enabled(dut_host))

    restart_bgp_and_wait_established(dut_host, eos_dev, remote_addr)

    log_step(6, "nhcli: re-activate encryption. Verify CONFIG DB has encrypted auth_password, "
                "then BGP peering re-established")

    # nhcli: encryption-key encryption true / commit
    nhcli_activate_encryption(dut_host)
    restart_bgp_and_wait_established(dut_host, eos_dev, remote_addr)

    encrypted = dut_host.bgp_get_peer_password(dut_peer)
    pytest_assert(encrypted != BGP_PASSWORD)

    decrypted = dut_host.master_key_manager.decrypt_string(encrypted)
    pytest_assert(decrypted == BGP_PASSWORD)

    log_step(7, "nhcli: generate a new master encryption key. Verify the new key is only staged, then "
                "BGP peering re-established")

    # nhcli: encryption-key generate / commit -- stages only, does not activate.
    nhcli_set_random_master_key(dut_host)
    restart_bgp_and_wait_established(dut_host, eos_dev, remote_addr)

    content = read_key_file(dut_host)
    key_b = staged_candidate_key(content)
    pytest_assert(key_b != key_a, "a second generate staged the same key")
    pytest_assert(active_key(content) == key_a and content["enabled"], content)

    encrypted_unchanged = dut_host.bgp_get_peer_password(dut_peer)
    pytest_assert(encrypted_unchanged is not None and encrypted_unchanged == encrypted)

    decrypted = dut_host.master_key_manager.decrypt_string(encrypted_unchanged)
    pytest_assert(decrypted == BGP_PASSWORD)

    log_step(8, "nhcli: de-activate encryption. Verify the staged key is the new encryption key, "
                "then BGP peering re-established")

    # nhcli: encryption-key encryption false / commit
    nhcli_deactivate_encryption(dut_host)
    restart_bgp_and_wait_established(dut_host, eos_dev, remote_addr)

    plain_password = dut_host.bgp_get_peer_password(dut_peer)
    pytest_assert(plain_password == BGP_PASSWORD)
    pytest_assert(get_saved_bgp_peer_password(dut_host, dut_peer) == BGP_PASSWORD,
                  "{} does not hold the plaintext auth_password after deactivate".format(SAVED_CONFIG_DB))
    pytest_assert(not get_registry_status(dut_host)["enabled"])
    pytest_assert(not nhcli_master_key_enabled(dut_host))

    pytest_assert(staged_candidate_key(read_key_file(dut_host)) == key_b)

    log_step(9, "nhcli: activate encryption. Verify new key is used for encryption, then BGP "
                "peering re-established")

    # nhcli: encryption-key encryption true / commit -- promotes the key B candidate staged in
    # step 7, since nothing re-staged a key since.
    nhcli_activate_encryption(dut_host)
    restart_bgp_and_wait_established(dut_host, eos_dev, remote_addr)

    encrypted_after_rotation = dut_host.bgp_get_peer_password(dut_peer)
    pytest_assert(encrypted_after_rotation is not None and encrypted_after_rotation != encrypted_unchanged)

    decrypted = dut_host.master_key_manager.decrypt_string(encrypted_after_rotation)
    pytest_assert(decrypted == BGP_PASSWORD)

    # The ciphertext changing proves nothing about the key: every encryption draws a fresh nonce.
    content = read_key_file(dut_host)
    pytest_assert(content["enabled"] and active_key(content) == key_b and content["candidate_key"] is None,
                  "the staged key was not promoted: {}".format(content))

    log_step(10, "nhcli: generate a random master encryption key, then activate. BGP peering "
                 "re-established")

    # nhcli: encryption-key generate / commit, then encryption-key encryption true / commit
    nhcli_set_random_master_key(dut_host)
    nhcli_activate_encryption(dut_host)

    restart_bgp_and_wait_established(dut_host, eos_dev, remote_addr)

    encryption_key = active_key(read_key_file(dut_host))
    pytest_assert(encryption_key not in (key_a, key_b), "a third generate reused an earlier key")

    logger.info("test_master_key_manager_nhcli complete")


def _assert_password_encrypted(dut_host, peer, password, result, writer, saved):
    """`writer` (whose run gave `result`) stored `password` on `peer` as ciphertext that decrypts back to it,
    in CONFIG DB and, if `saved`, in the saved config. Messages name the length, never the password."""
    pytest_assert(result["rc"] == 0, "{} of a {}-character password on {} failed (rc={}):\n{}".format(
        writer, len(password), peer, result["rc"], _output(result).replace(password, REDACTED)))
    stores = {"CONFIG DB": dut_host.bgp_get_peer_password(peer)}
    if saved:
        stores[SAVED_CONFIG_DB] = get_saved_bgp_peer_password(dut_host, peer)
    for where, stored in stores.items():
        pytest_assert(stored not in (None, password), "after {}, auth_password on {} in {} is not ciphertext of "
                      "the {}-character password".format(writer, peer, where, len(password)))
        pytest_assert(dut_host.master_key_manager.decrypt_string(stored) == password,
                      "after {}, auth_password on {} in {} does not decrypt to the {}-character password".format(
                          writer, peer, where, len(password)))


@pytest.mark.parametrize("use_peer_group", [False, True], ids=["neighbor", "peer_group"])
def test_master_key_nhcli_base64_shaped_password(use_peer_group, setup):
    test_peerings = setup
    dut_host = test_peerings.duthost
    entry_path, dut_peer = _leak_probe_entry(use_peer_group)
    table, key = dut_host._bgp_peer_config_entry(dut_peer)
    first, *rest = BASE64_SHAPED_PASSWORDS

    if master_key_state_left(dut_host, MASTER_KEY_FILE):
        reset_master_key_state(dut_host, test_peerings.dut_asn, test_peerings.peerings[0])

    log_step(1, "generate and activate a key")
    _nhcli_master_key_apply(
        dut_host,
        ["encryption-key generate", "encryption-key encryption true"],
        "nhcli `encryption-key generate` + `encryption-key encryption true`",
    )

    try:
        log_step(2, "create the admin-down dummy {} with a {}-character base64 password".format(dut_peer, len(first)))
        result = _nhcli_run_script(dut_host, _leak_probe_lines(use_peer_group, first) + ["commit"])
        _assert_password_encrypted(dut_host, dut_peer, first, result, "nhcli commit", saved=True)
        for step, password in enumerate(rest, start=3):
            log_step(step, "commit a {}-character base64 password".format(len(password)))
            result = _nhcli_run_script(dut_host, [_auth_password_line(entry_path, password), "commit"])
            _assert_password_encrypted(dut_host, dut_peer, password, result, "nhcli commit", saved=True)

        password = rest[0]
        log_step(len(rest) + 3, "config apply-patch a {}-character base64 password".format(len(password)))
        # The steps above set the leaf, so "replace" is the op YANG validation accepts.
        patch_path = "/{}/{}/auth_password".format(table, key)
        saved_before = get_saved_bgp_peer_password(dut_host, dut_peer)
        result = _apply_patch(dut_host, [{"op": "replace", "path": patch_path, "value": password}])
        _assert_password_encrypted(dut_host, dut_peer, password, result, "config apply-patch", saved=False)
        pytest_assert(get_saved_bgp_peer_password(dut_host, dut_peer) == saved_before,
                      "config apply-patch changed the saved config")
    finally:
        _delete_leak_probe_entry(dut_host, entry_path, dut_peer)

    logger.info("test_master_key_nhcli_base64_shaped_password complete")


def _as_login_user(command):
    """`command` run as the unprivileged login user. SonicHost runs its shell commands with become,
    so leaving out `sudo` alone would still run them as root."""
    return 'sudo -u "${{SUDO_USER:-admin}}" -- sh -c {}'.format(shlex.quote(command))


def _output(result):
    return result["stdout"] + "\n" + result["stderr"]


def _dicts_with(node, key):
    """Every dict carrying `key` anywhere in a parsed JSON document."""
    if isinstance(node, dict):
        if key in node:
            yield node
        children = node.values()
    elif isinstance(node, list):
        children = node
    else:
        return
    for child in children:
        yield from _dicts_with(child, key)


def _find_value(node, key):
    """First value stored under `key` anywhere in a parsed JSON document."""
    if isinstance(node, dict):
        if key in node:
            return node[key]
        children = node.values()
    elif isinstance(node, list):
        children = node
    else:
        return None
    for child in children:
        found = _find_value(child, key)
        if found is not None:
            return found
    return None


def test_master_key_nhcli_commit_contract(setup):
    test_peerings = setup
    dut_host = test_peerings.duthost
    peering = test_peerings.peerings[0]
    eos_asn = peering.eos_asn
    eos_dev = peering.eos_device
    remote_addr = peering.eos_peer_addr
    dut_addr = peering.dut_peer_addr

    if master_key_state_left(dut_host, MASTER_KEY_FILE):
        reset_master_key_state(dut_host, test_peerings.dut_asn, peering)

    with dut_host.sonic_config_mode():
        result = dut_host.bgp_set_peer_password(test_peerings.dut_asn, remote_addr, BGP_PASSWORD)
        pytest_assert(result.get("rc", 0) == 0, "Failed to set DUT-side BGP password: {}".format(result))
        # A second set finds the password present and replaces it rather than adding it.
        result = dut_host.bgp_set_peer_password(test_peerings.dut_asn, remote_addr, BGP_PASSWORD)
        pytest_assert(result.get("rc", 0) == 0, "Failed to replace DUT-side BGP password: {}".format(result))
    pytest_assert(dut_host.bgp_get_peer_password(remote_addr) == BGP_PASSWORD)
    eos_dev.bgp_set_peer_password(eos_asn, dut_addr, BGP_PASSWORD)
    restart_bgp_and_wait_established(dut_host, eos_dev, remote_addr)

    log_step("a", "encryption true with nothing staged is refused before anything is applied")
    result = _nhcli_run_script(dut_host, ["encryption-key encryption true", "commit"])
    pytest_assert(result["rc"] != 0, "commit must be refused:\n{}".format(_output(result)))
    pytest_assert("no candidate key is staged" in _output(result), _output(result))
    status = get_registry_status(dut_host)
    pytest_assert(not status["enabled"] and not status["candidate_key_staged"], status)
    pytest_assert(dut_host.bgp_get_peer_password(remote_addr) == BGP_PASSWORD)
    # There is no typed-key form: a key on master-key-manager's command line would show in process
    # listings and accounting. The line is refused with the usage and the value is never echoed.
    for line in ["encryption-key set {}".format(TYPED_KEY), "encryption-key set generate"]:
        result = _nhcli_run_script(dut_host, [line, "commit"])
        pytest_assert(result["rc"] != 0, "`{}` must be refused:\n{}".format(line, _output(result)))
        pytest_assert("Usage: encryption-key" in _output(result), _output(result))
        pytest_assert(TYPED_KEY not in _output(result), "the typed key was echoed:\n{}".format(_output(result)))
        pytest_assert(not get_registry_status(dut_host)["candidate_key_staged"],
                      "`{}` must stage nothing".format(line))
    # `generate` has no abbreviation.
    result = _nhcli_run_script(dut_host, ["encryption-key gen", "commit"])
    pytest_assert(result["rc"] != 0, "`encryption-key gen` must be refused:\n{}".format(_output(result)))
    pytest_assert(not get_registry_status(dut_host)["candidate_key_staged"],
                  "`encryption-key gen` must stage nothing")

    log_step("b", "commit test names the pending operation and neither runs nor clears it")
    result = _nhcli_run_script(
        dut_host, ["encryption-key generate", "commit test", "show | compare", "discard"])
    pytest_assert(result["rc"] == 0, _output(result))
    # `commit test` names the staged operation, and `show | compare` still names it afterwards:
    # it was not cleared.
    pytest_assert(
        _output(result).count("Staged encryption-key operations, run at commit: stage a generated key.") >= 2,
        _output(result))
    pytest_assert(not get_registry_status(dut_host)["candidate_key_staged"],
                  "commit test must not stage the key")

    log_step("c", "key + encryption true in one commit activates that key")
    checkpoints_before = checkpoint_names(dut_host)
    _nhcli_master_key_apply(
        dut_host,
        ["encryption-key generate", "encryption-key encryption true"],
        "nhcli `encryption-key generate` + `encryption-key encryption true` in one commit",
    )
    content = read_key_file(dut_host)
    # The generated key became the active one: none is left staged.
    pytest_assert(content["enabled"] and content["candidate_key"] is None, content)
    contract_key = active_key(content)

    log_step("d", "the saved config holds the rewritten secret, no drift, and a checkpoint was taken")
    live = dut_host.bgp_get_peer_password(remote_addr)
    saved = get_saved_bgp_peer_password(dut_host, remote_addr)
    pytest_assert(saved is not None and saved != BGP_PASSWORD,
                  "{} still holds a plaintext auth_password after activate".format(SAVED_CONFIG_DB))
    pytest_assert(saved == live, "saved auth_password {!r} != live {!r}".format(saved, live))
    pytest_assert(dut_host.master_key_manager.decrypt_string(saved) == BGP_PASSWORD)
    pytest_assert(checkpoint_names(dut_host) - checkpoints_before,
                  "no checkpoint taken for the encryption-key commit")
    result = _nhcli_run_script(dut_host, ["commit"], on_drift=None)
    pytest_assert(result["rc"] == 0,
                  "running config drifted from the saved config after activate:\n{}".format(_output(result)))
    restart_bgp_and_wait_established(dut_host, eos_dev, remote_addr)

    log_step("e", "commit confirmed is refused while encryption-key operations are pending")
    result = _nhcli_run_script(dut_host, ["encryption-key encryption false", "commit confirmed 5"])
    pytest_assert(result["rc"] != 0, _output(result))
    pytest_assert("not supported while encryption-key operations are pending" in _output(result), _output(result))
    pytest_assert(get_registry_status(dut_host)["enabled"] is True, "encryption must still be on")

    log_step("f", "a failing -f line never echoes the typed key")
    for line in [
        "encryption-key {}".format(ECHO_CANARY),
        "enc kye {}".format(ECHO_CANARY),
        "st encryption-key set {}".format(ECHO_CANARY),
        "encryption-key encryption true key {}".format(ECHO_CANARY),
    ]:
        result = _nhcli_run_script(dut_host, [line, "commit"])
        pytest_assert(result["rc"] != 0, "`{}` must fail:\n{}".format(line, _output(result)))
        pytest_assert(ECHO_CANARY not in _output(result),
                      "`{}` echoed the typed key:\n{}".format(line, _output(result)))
    pytest_assert(get_registry_status(dut_host)["candidate_key_staged"] is False,
                  "a refused line must stage nothing")

    log_step("g", "staged encryption-key work survives the rebuild `enable experimental` triggers")
    _nhcli_master_key_apply(
        dut_host,
        ["encryption-key generate", "enable experimental"],
        "nhcli `encryption-key generate` across `enable experimental`",
    )
    content = read_key_file(dut_host)
    pytest_assert(content["candidate_key"] is not None,
                  "the key staged before the rebuild was not run at commit: {}".format(content))
    pytest_assert(staged_candidate_key(content) != contract_key, "the staged key must be a new one")
    pytest_assert(active_key(content) == contract_key and content["enabled"], content)

    log_step("h", "show encryption-key status runs for the unprivileged login user, and | json returns an object")
    uid = dut_host.shell(_as_login_user("id -u"))["stdout"].strip()
    pytest_assert(uid not in ("", "0"), "the login user must not be root (uid {!r})".format(uid))
    result = dut_host.shell(_as_login_user('{} -c "show encryption-key status"'.format(NHCLI_BIN)),
                            module_ignore_errors=True)
    pytest_assert(result["rc"] == 0, _output(result))
    match = NHCLI_ENABLED_RE.search(result["stdout"])
    pytest_assert(match is not None and match.group(1).lower() == "true", result["stdout"])
    status_json = nhcli_encryption_key_status_json(dut_host, as_login_user=True)
    pytest_assert(str(_find_value(status_json, "Encryption")).lower() == "true", status_json)
    pytest_assert(str(_find_value(status_json, "Candidate Key Staged")).lower() == "true", status_json)
    protected = [row for row in _dicts_with(status_json, "Table")
                 if row["Table"] == "BGP_NEIGHBOR" and "auth_password" in str(row.get("Fields", ""))]
    pytest_assert(protected, "the Protected Fields section must list BGP_NEIGHBOR auth_password:\n{}".format(
        status_json))

    log_step("i", "no log record carries the typed key, and the search ran")
    # Searched for the key value alone, which is unique to this run, so any spelling of the command
    # line (`--key <k>`, `--key=<k>`, a wrapper, an absolute path) is caught. The pattern is read
    # from a file, so the grep's own logged command line cannot match itself; zgrep also covers
    # generations rotated mid-run.
    assert_text_absent(dut_host, TYPED_KEY, "sudo zgrep -qFf {pattern} /var/log/auth.log* /var/log/syslog*",
                       "auth.log*/syslog*", "the typed master key")

    logger.info("test_master_key_nhcli_commit_contract complete")


def _nhcli_rollback(dut_host, checkpoint):
    """`rollback name <checkpoint>` through `nhcli -f`, which applies it without a prompt."""
    return _nhcli_run_script(dut_host, ["rollback name {}".format(checkpoint)])


# Run on the DUT, where pexpect comes with sonic-utilities. nhcli reads plain lines from a pty
# that does not answer its cursor query, so the session is driven like a console.
_INTERACTIVE_ROLLBACK = r"""
import json, os, sys
import pexpect

nhcli, checkpoint, answer = sys.argv[1:4]
config_prompt = r"(?<!\S)nhcli#(?: \[experimental\])? \[edit(?: [^\]\r\n]*)?\]"
child = pexpect.spawn(nhcli, ["-C", "--on-drift", "save"], encoding="utf-8", timeout=120,
                      dimensions=(50, 400), env=dict(os.environ, TERM="dumb"))
result = {"prompt": None, "output": None}
try:
    child.expect(config_prompt)
    child.sendline("rollback name " + checkpoint)
    if child.expect([r"\[y/N\]: ", config_prompt]) == 1:
        result["output"] = child.before
    else:
        result["prompt"] = child.before
        child.sendline(answer)
        child.expect(config_prompt, timeout=900)
        result["output"] = child.before
    child.sendline("exit")
    left = [pexpect.EOF, r"(?<!\S)nhcli>"]
    if child.expect(left + [r"\[y/N\]: "]) == 2:
        child.sendline("y")
        child.expect(left)
finally:
    child.close(force=True)
print(json.dumps(result))
"""


def _nhcli_rollback_interactive(dut_host, checkpoint, answer):
    """`rollback name <checkpoint>` in an interactive `nhcli -C` session, answering its
    confirmation prompt with `answer`. Returns {"prompt": the text the prompt showed, or None
    when nothing asked, "output": what the session printed after the answer}."""
    dut_host.copy(content=_INTERACTIVE_ROLLBACK, dest=NHCLI_INTERACTIVE_SCRIPT, mode="0600")
    try:
        result = dut_host.shell(
            "sudo python3 {} {} {} {}".format(NHCLI_INTERACTIVE_SCRIPT, NHCLI_BIN, shlex.quote(checkpoint), answer),
            module_ignore_errors=True,
        )
    finally:
        dut_host.shell("sudo rm -f " + NHCLI_INTERACTIVE_SCRIPT, module_ignore_errors=True)
    pytest_assert(result["rc"] == 0, "the interactive nhcli session failed:\n{}".format(_output(result)))
    return json.loads(result["stdout"].strip().splitlines()[-1])


def test_master_key_nhcli_rollback(setup):
    test_peerings = setup
    dut_host = test_peerings.duthost
    peering = test_peerings.peerings[0]
    eos_dev = peering.eos_device
    remote_addr = peering.eos_peer_addr
    checkpoint = "enc_on"
    checkpoint_file = "{}/{}.cp.json".format(CHECKPOINT_DIR, checkpoint)

    if master_key_state_left(dut_host, MASTER_KEY_FILE):
        reset_master_key_state(dut_host, test_peerings.dut_asn, peering)

    log_step(1, "BGP password on both sides, then generate and activate key A")
    key_a = set_password_and_activate_key(dut_host, test_peerings, peering)
    ciphertext = dut_host.bgp_get_peer_password(remote_addr)
    pytest_assert(ciphertext not in (None, BGP_PASSWORD), "auth_password is not encrypted: {!r}".format(ciphertext))
    restart_bgp_and_wait_established(dut_host, eos_dev, remote_addr)

    log_step(2, "name the checkpoint the activation took; it holds the password encrypted with key A")
    result = _nhcli_run_script(dut_host, ["rollback rename last 0 to {}".format(checkpoint)])
    pytest_assert(result["rc"] == 0, _output(result))
    pytest_assert(get_saved_bgp_peer_password(dut_host, remote_addr, checkpoint_file) == ciphertext,
                  "checkpoint {} does not hold the encrypted auth_password".format(checkpoint))
    pytest_assert(encrypted_with(ciphertext, key_a), "auth_password is not marked as encrypted with key A")

    log_step(3, "after a deactivate, re-activating the retired key A makes the checkpoint restorable")
    nhcli_deactivate_encryption(dut_host)
    pytest_assert(dut_host.bgp_get_peer_password(remote_addr) == BGP_PASSWORD)
    pytest_assert(staged_candidate_key(read_key_file(dut_host)) == key_a,
                  "deactivate must keep key A as the candidate")
    nhcli_activate_encryption(dut_host)
    content = read_key_file(dut_host)
    pytest_assert(content["enabled"] and active_key(content) == key_a, content)
    # Re-activation encrypted the password again under a fresh nonce, so only an applied rollback
    # puts the checkpoint's exact value back.
    reencrypted = dut_host.bgp_get_peer_password(remote_addr)
    pytest_assert(reencrypted != ciphertext,
                  "re-activation left the checkpoint's ciphertext in place: {!r}".format(reencrypted))
    result = _nhcli_rollback(dut_host, checkpoint)
    pytest_assert(result["rc"] == 0, "the rollback must apply:\n{}".format(_output(result)))
    pytest_assert("Rollback to checkpoint '{}' applied".format(checkpoint) in _output(result), _output(result))
    restored = dut_host.bgp_get_peer_password(remote_addr)
    pytest_assert(restored == ciphertext,
                  "the rollback did not restore the checkpoint's ciphertext: {!r}".format(restored))
    pytest_assert(dut_host.master_key_manager.decrypt_string(restored) == BGP_PASSWORD,
                  "the restored auth_password {!r} does not decrypt to the password".format(restored))
    restart_bgp_and_wait_established(dut_host, eos_dev, remote_addr)

    log_step(4, "after a rotation to key B and key A aging out, an interactive rollback warns, and is refused on a yes")
    _nhcli_master_key_apply(
        dut_host,
        ["encryption-key generate", "encryption-key encryption true"],
        "nhcli `encryption-key generate` + `encryption-key encryption true` (rotate to key B)",
    )
    content = read_key_file(dut_host)
    pytest_assert(active_key(content) != key_a and content["candidate_key"] is None,
                  "the rotation must take key A out of both slots: {}".format(content))
    pytest_assert(key_a in retired_keys(content), "key A must be a retired key: {}".format(content))
    forget_retired_keys(dut_host)
    restart_bgp_and_wait_established(dut_host, eos_dev, remote_addr)
    before = dut_host.bgp_get_peer_password(remote_addr)
    _, sessions_before = bgp_session_counters(dut_host, remote_addr)
    session = _nhcli_rollback_interactive(dut_host, checkpoint, "y")
    pytest_assert(session["prompt"] is not None, "the rollback did not ask:\n{}".format(session["output"]))
    # The warning the rollback prompt shows for a password the key file has no key for.
    pytest_assert("does not hold the key" in session["prompt"], session["prompt"])
    pytest_assert("Refusing to write a password" in session["output"], session["output"])
    pytest_assert(dut_host.bgp_get_peer_password(remote_addr) == before,
                  "the refused rollback changed auth_password")
    pytest_assert(dut_host.master_key_manager.decrypt_string(before) == BGP_PASSWORD,
                  "auth_password {!r} does not decrypt with key B".format(before))
    assert_session_not_reset(dut_host, remote_addr, sessions_before, "the refused interactive rollback")
    restart_bgp_and_wait_established(dut_host, eos_dev, remote_addr)

    log_step("4b", "without a terminal, the same rollback is refused, naming the password with no key")
    _, sessions_before = bgp_session_counters(dut_host, remote_addr)
    result = _nhcli_rollback(dut_host, checkpoint)
    pytest_assert(result["rc"] != 0, "the rollback must be refused:\n{}".format(_output(result)))
    # The refusal a rollback gets when it writes a password the key file has no key for.
    pytest_assert("Refusing to write a password" in _output(result), _output(result))
    # Other secrets in the checkpoint, such as an SNMP_COMMUNITY row key, are listed alongside it.
    refusal = next((line for line in _output(result).splitlines() if "Refusing to write a password" in line), "")
    pytest_assert("{} auth_password".format("|".join(dut_host._bgp_peer_config_entry(remote_addr))) in refusal
                  and "ciphertext the master key file has no key for" in refusal, _output(result))
    pytest_assert(dut_host.bgp_get_peer_password(remote_addr) == before,
                  "the refused rollback changed auth_password")
    assert_session_not_reset(dut_host, remote_addr, sessions_before, "the refused rollback")
    restart_bgp_and_wait_established(dut_host, eos_dev, remote_addr)

    logger.info("test_master_key_nhcli_rollback complete")


def test_master_key_nhcli_rollback_across_key_change(setup):
    test_peerings = setup
    dut_host = test_peerings.duthost
    peering = test_peerings.peerings[0]
    eos_dev = peering.eos_device
    remote_addr = peering.eos_peer_addr
    checkpoint = "key_a"
    checkpoint_file = "{}/{}.cp.json".format(CHECKPOINT_DIR, checkpoint)

    if master_key_state_left(dut_host, MASTER_KEY_FILE):
        reset_master_key_state(dut_host, test_peerings.dut_asn, peering)

    log_step(1, "BGP password on both sides, activate key A, name the checkpoint the activation took, save the config")
    key_a = set_password_and_activate_key(dut_host, test_peerings, peering)
    result = _nhcli_run_script(dut_host, ["rollback rename last 0 to {}".format(checkpoint)])
    pytest_assert(result["rc"] == 0, _output(result))
    dut_host.shell("sudo config save -y {}".format(KEY_A_CONFIG_DB))
    ciphertext = get_saved_bgp_peer_password(dut_host, remote_addr, checkpoint_file)
    for path, stored in ((checkpoint_file, ciphertext),
                         (KEY_A_CONFIG_DB, get_saved_bgp_peer_password(dut_host, remote_addr, KEY_A_CONFIG_DB))):
        pytest_assert(encrypted_with(stored, key_a),
                      "{} does not hold auth_password encrypted with key A: {!r}".format(path, stored))

    log_step(2, "rotate to key B")
    _nhcli_master_key_apply(
        dut_host,
        ["encryption-key generate", "encryption-key encryption true"],
        "nhcli `encryption-key generate` + `encryption-key encryption true` (rotate to key B)",
    )
    content = read_key_file(dut_host)
    pytest_assert(active_key(content) != key_a and content["candidate_key"] is None,
                  "key A must be in neither key slot: {}".format(content))
    pytest_assert(key_a in retired_keys(content), "key A must be a retired key: {}".format(content))
    restart_bgp_and_wait_established(dut_host, eos_dev, remote_addr)

    log_step(3, "the rollback applies under key B and does not reset the live session")
    _, sessions_before = bgp_session_counters(dut_host, remote_addr)
    result = _nhcli_rollback(dut_host, checkpoint)
    pytest_assert(result["rc"] == 0, "the rollback must apply:\n{}".format(_output(result)))
    pytest_assert("Rollback to checkpoint '{}' applied".format(checkpoint) in _output(result), _output(result))
    restored = dut_host.bgp_get_peer_password(remote_addr)
    pytest_assert(encrypted_with(restored, active_key(content))
                  and dut_host.master_key_manager.decrypt_string(restored) == BGP_PASSWORD,
                  "auth_password {!r} is not the password encrypted with key B".format(restored))
    assert_session_not_reset(dut_host, remote_addr, sessions_before, "the rollback")
    restart_bgp_and_wait_established(dut_host, eos_dev, remote_addr)

    log_step("3b", "`config reload` of the config saved under key A loads it under key B")
    dut_host.shell("sudo mv {} {}".format(KEY_A_CONFIG_DB, SAVED_CONFIG_DB))
    config_reload(dut_host, safe_reload=True, wait_for_bgp=True)
    restored = dut_host.bgp_get_peer_password(remote_addr)
    pytest_assert(encrypted_with(restored, active_key(content))
                  and dut_host.master_key_manager.decrypt_string(restored) == BGP_PASSWORD,
                  "auth_password {!r} is not the password encrypted with key B".format(restored))

    log_step(4, "with encryption off, the rollback applies and stores the password as plaintext")
    nhcli_deactivate_encryption(dut_host)
    restart_bgp_and_wait_established(dut_host, eos_dev, remote_addr)
    _, sessions_before = bgp_session_counters(dut_host, remote_addr)
    result = _nhcli_rollback(dut_host, checkpoint)
    pytest_assert(result["rc"] == 0, "the rollback must apply:\n{}".format(_output(result)))
    pytest_assert("Rollback to checkpoint '{}' applied".format(checkpoint) in _output(result), _output(result))
    restored = dut_host.bgp_get_peer_password(remote_addr)
    pytest_assert(restored == BGP_PASSWORD, "auth_password {!r} is not the plaintext password".format(restored))
    assert_session_not_reset(dut_host, remote_addr, sessions_before, "the rollback")
    restart_bgp_and_wait_established(dut_host, eos_dev, remote_addr)

    logger.info("test_master_key_nhcli_rollback_across_key_change complete")


def _leak_probe_entry(use_peer_group):
    """(nhcli config path, CONFIG DB peer) of the dummy entry the password goes on."""
    if use_peer_group:
        return "routing bgp peer-group default {}".format(LEAK_PEER_GROUP), LEAK_PEER_GROUP
    return "routing bgp neighbor default {}".format(LEAK_NEIGHBOR), LEAK_NEIGHBOR


def _auth_password_line(path, password):
    """The nhcli line that sets `password`, double-quoted, on `path`."""
    return 'set {} auth-password "{}"'.format(path, password)


def _delete_leak_probe_entry(dut_host, entry_path, dut_peer):
    """Remove the dummy entry through nhcli, or from CONFIG DB directly if that fails."""
    result = _nhcli_run_script(dut_host, ["delete {}".format(entry_path), "commit"])
    if result["rc"] != 0:
        logger.warning("removing the dummy %s failed (rc=%s); deleting the CONFIG DB entry directly:\n%s",
                       dut_peer, result["rc"], _output(result))
        dut_host.shell("sonic-db-cli CONFIG_DB DEL {}".format(
            shlex.quote("|".join(dut_host._bgp_peer_config_entry(dut_peer)))), module_ignore_errors=True)


def _leak_probe_lines(use_peer_group, password):
    path, _ = _leak_probe_entry(use_peer_group)
    lines = [] if use_peer_group else ["set {} asn {}".format(path, LEAK_NEIGHBOR_ASN)]
    return lines + ["set {} admin-status down".format(path), _auth_password_line(path, password)]


def _syslog_since(dut_host, marker):
    """The syslog written after `marker`, as one text."""
    return "\n".join(dut_host.syslog_since(marker, tag=MARKER_TAG) or [])


def _gcu_patch_lines(text, peer):
    """GCU's "Patch Applier" lines in `text` that carry the dummy entry."""
    return [line for line in text.splitlines()
            if "Patch Applier" in line and "default|{}".format(peer) in line]


def _techsupport_logs_dir(dut_host):
    """Run a root-made `nhcli techsupport` and return a directory holding its contents: the bundle
    is searched as a directory, extracting it first when it is an archive. The `logs` group adds
    every rotated file of each log, where a leaked line can already be on a busy DUT."""
    result = dut_host.shell('sudo {} -c "techsupport path {} logs"'.format(NHCLI_BIN, TECHSUPPORT_OUT),
                            module_ignore_errors=True)
    pytest_assert(result["rc"] == 0, "nhcli techsupport failed:\n{}".format(_output(result)))
    if dut_host.shell("sudo test -d " + TECHSUPPORT_OUT, module_ignore_errors=True)["rc"] == 0:
        return TECHSUPPORT_OUT
    bundle = dut_host.shell("sudo sh -c 'ls -d {}.* 2>/dev/null | head -1'".format(TECHSUPPORT_OUT))["stdout"].strip()
    pytest_assert(bundle, "nhcli techsupport left no bundle at {}*".format(TECHSUPPORT_OUT))
    dut_host.shell("sudo rm -rf {0} && sudo mkdir -p {0} && sudo tar -xf {1} -C {0}".format(
        TECHSUPPORT_EXTRACT, bundle))
    return TECHSUPPORT_EXTRACT


@pytest.mark.parametrize("use_peer_group", [False, True], ids=["neighbor", "peer_group"])
def test_master_key_nhcli_password_not_logged(use_peer_group, setup, tbinfo, ptfhost):
    test_peerings = setup
    dut_host = test_peerings.duthost
    peering = test_peerings.peerings[0]
    entry_path, dut_peer = _leak_probe_entry(use_peer_group)
    password = "LeakProbe-{}@2026".format(uuid.uuid4().hex[:8])
    leaked = "the plaintext BGP password"
    ptf_ip = tbinfo["ptf_ip"]

    if master_key_state_left(dut_host, MASTER_KEY_FILE):
        reset_master_key_state(dut_host, test_peerings.dut_asn, peering)

    log_step(1, "nhcli: generate and activate a key; show encryption-key status reports it on")
    _nhcli_master_key_apply(
        dut_host,
        ["encryption-key generate", "encryption-key encryption true"],
        "nhcli `encryption-key generate` + `encryption-key encryption true`",
    )
    pytest_assert(nhcli_master_key_enabled(dut_host) is True)

    try:
        log_step(2, "capture remote syslog to {} and commit the auth-password on {}".format(ptf_ip, dut_peer))
        vrf = "mgmt" if is_mgmt_vrf_enabled(dut_host) else None
        with capture_remote_syslog(dut_host, ptfhost, ptf_ip, vrf=vrf, seconds=SYSLOG_CAPTURE_SECONDS) as (
                capture_result, capture_file):
            marker = "master-key-nhcli-leak-{}".format(uuid.uuid4().hex[:8])
            dut_host.log_syslog_marker(marker, tag=MARKER_TAG)
            lines = _leak_probe_lines(use_peer_group, password) + ["commit"]
            result = _nhcli_run_script(dut_host, lines)
            pytest_assert(result["rc"] == 0, "nhcli commit of the auth-password on {} failed (rc={}):\n{}".format(
                dut_peer, result["rc"], _output(result).replace(password, REDACTED)))
            pytest_assert(password not in _output(result), "the nhcli commit output holds {}".format(leaked))
            # Rsyslog writes and forwards asynchronously, so the capture runs until the local
            # copy of the commit's GCU lines is there.
            pytest_assert(wait_until(30, 2, 0, lambda: _gcu_patch_lines(_syslog_since(dut_host, marker), dut_peer)),
                          "no GCU Patch Applier line for {} in syslog after the commit".format(dut_peer))
            # tcpdump runs on the PTF. "[t]" keeps the pattern from matching the shell that runs pkill.
            ptfhost.shell("pkill -INT -f {}".format(shlex.quote("[t]cpdump .*" + capture_file)),
                          module_ignore_errors=True)
            payloads = read_syslog_payloads(ptfhost, capture_result, capture_file, seconds=SYSLOG_CAPTURE_SECONDS)

        log_step(3, "CONFIG DB holds ciphertext and the saved config holds no plaintext")
        _assert_password_encrypted(dut_host, dut_peer, password, result, "nhcli commit", saved=False)
        assert_text_absent(dut_host, password, "sudo grep -qFf {{pattern}} {}".format(SAVED_CONFIG_DB),
                           SAVED_CONFIG_DB, leaked)

        log_step(4, "syslog has the GCU patch with auth_password redacted, and no log holds the plaintext")
        patch_lines = _gcu_patch_lines(_syslog_since(dut_host, marker), dut_peer)
        redacted = '"auth_password": "{}"'.format(REDACTED)
        pytest_assert(any(redacted in line for line in patch_lines),
                      "no GCU Patch Applier line logs auth_password as {}:\n{}".format(
                          REDACTED, "\n".join(patch_lines)))
        assert_text_absent(dut_host, password, "sudo zgrep -qFf {pattern} /var/log/syslog* /var/log/auth.log*",
                           "/var/log/syslog* and /var/log/auth.log*", leaked)

        log_step(5, "the remote syslog stream carries the GCU lines but no plaintext")
        pytest_assert(_gcu_patch_lines("\n".join(payloads), dut_peer),
                      "the capture to {} holds no GCU Patch Applier line, so it proves nothing".format(ptf_ip))
        pytest_assert(not any(password in payload for payload in payloads),
                      "the remote syslog stream to {} holds {}".format(ptf_ip, leaked))

        log_step(6, "no syslog or auth.log member of a root-made nhcli techsupport bundle holds the plaintext")
        bundle_dir = _techsupport_logs_dir(dut_host)
        logs = dut_host.shell("sudo find {} -type f \\( -name 'syslog*' -o -name 'auth.log*' \\)".format(
            bundle_dir))["stdout"].split()
        pytest_assert(any("syslog" in os.path.basename(f) for f in logs),
                      "the techsupport bundle in {} has no syslog member".format(bundle_dir))
        assert_text_absent(
            dut_host, password, "sudo zgrep -qFf {{pattern}} {}".format(" ".join(shlex.quote(f) for f in logs)),
            "the techsupport syslog and auth.log members", leaked)
    finally:
        result = _nhcli_run_script(dut_host, ["delete {}".format(entry_path), "commit"])
        if result["rc"] != 0:
            logger.warning("removing the dummy %s failed (rc=%s); module teardown rolls it back:\n%s",
                           dut_peer, result["rc"], _output(result))
        dut_host.shell("sudo rm -rf {}* {}".format(TECHSUPPORT_OUT, TECHSUPPORT_EXTRACT), module_ignore_errors=True)

    logger.info("test_master_key_nhcli_password_not_logged complete")


def _apply_patch(dut_host, ops, *flags):
    """`config apply-patch` of `ops`, written 0600 since they can hold a password, with `flags`."""
    dut_host.copy(content=json.dumps(ops), dest=GCU_PATCH_FILE, mode="0600")
    try:
        return dut_host.shell("sudo config apply-patch {} {}".format(" ".join(flags), GCU_PATCH_FILE),
                              module_ignore_errors=True)
    finally:
        dut_host.shell("sudo rm -f " + GCU_PATCH_FILE, module_ignore_errors=True)


def test_master_key_gcu_password_not_logged(setup):
    test_peerings = setup
    dut_host = test_peerings.duthost
    peering = test_peerings.peerings[0]
    password = "LeakProbe-{}@2026".format(uuid.uuid4().hex[:8])
    leaked = "the plaintext BGP password"
    entry = "/BGP_NEIGHBOR/default|{}".format(LEAK_NEIGHBOR)
    add = [{"op": "add", "path": entry,
            "value": {"asn": LEAK_NEIGHBOR_ASN, "admin_status": "down", "auth_password": password}}]

    if master_key_state_left(dut_host, MASTER_KEY_FILE):
        reset_master_key_state(dut_host, test_peerings.dut_asn, peering)
    _nhcli_master_key_apply(
        dut_host,
        ["encryption-key generate", "encryption-key encryption true"],
        "nhcli `encryption-key generate` + `encryption-key encryption true`",
    )

    marker = "master-key-gcu-leak-{}".format(uuid.uuid4().hex[:8])
    dut_host.log_syslog_marker(marker, tag=MARKER_TAG)
    try:
        log_step(1, "a dry run prints the change with the password redacted")
        result = _apply_patch(dut_host, add, "--dry-run")
        output = _output(result)
        pytest_assert(result["rc"] == 0, "the dry run failed:\n{}".format(output.replace(password, REDACTED)))
        pytest_assert(REDACTED in output, "the dry run printed no redacted change, so it proves nothing:\n" + output)
        pytest_assert(password not in output, "the dry run output holds {}".format(leaked))
        pytest_assert(dut_host.bgp_get_peer_password(LEAK_NEIGHBOR) is None, "the dry run wrote the neighbor")

        log_step(2, "a patch that fails after adding the password reports the error redacted")
        failing = add + [{"op": "test", "path": entry + "/auth_password", "value": "not-" + password}]
        result = _apply_patch(dut_host, failing)
        output = _output(result)
        pytest_assert(result["rc"] != 0,
                      "the failing patch was applied:\n{}".format(output.replace(password, REDACTED)))
        pytest_assert(REDACTED in output, "the error shows no redacted value, so it proves nothing:\n" + output)
        pytest_assert(password not in output, "the failing patch's error holds {}".format(leaked))

        log_step(3, "applying the patch stores ciphertext, and no output or log holds the plaintext")
        result = _apply_patch(dut_host, add)
        output = _output(result)
        _assert_password_encrypted(dut_host, LEAK_NEIGHBOR, password, result, "config apply-patch", saved=False)
        pytest_assert(password not in output, "the apply-patch output holds {}".format(leaked))
        pytest_assert(wait_until(30, 2, 0, lambda: _gcu_patch_lines(_syslog_since(dut_host, marker), LEAK_NEIGHBOR)),
                      "no GCU Patch Applier line for {} in syslog after the apply".format(LEAK_NEIGHBOR))
        assert_text_absent(dut_host, password, "sudo zgrep -qFf {pattern} /var/log/syslog* /var/log/auth.log*",
                           "/var/log/syslog* and /var/log/auth.log*", leaked)
    finally:
        result = _apply_patch(dut_host, [{"op": "remove", "path": entry}])
        if result["rc"] != 0 and dut_host.bgp_get_peer_password(LEAK_NEIGHBOR) is not None:
            logger.warning("removing the dummy %s failed (rc=%s); module teardown rolls it back:\n%s",
                           LEAK_NEIGHBOR, result["rc"], _output(result))

    logger.info("test_master_key_gcu_password_not_logged complete")


def _peer_entry(config, peer):
    """`peer`'s BGP_NEIGHBOR or BGP_PEER_GROUP entry in `config`, the same choice as
    get_saved_bgp_peer_password makes."""
    table_name = "BGP_NEIGHBOR" if is_ip_address(peer) else "BGP_PEER_GROUP"
    key = "default|{}".format(peer)
    entry = config.get(table_name, {}).get(key)
    pytest_assert(entry is not None, "the config has no {}|{} entry".format(table_name, key))
    return entry


def config_load_variant(dut_host, config, peer, password, options="-y"):
    """`config load` with `options` of `config` with the peer's auth_password replaced."""
    variant = json.loads(json.dumps(config))
    _peer_entry(variant, peer)["auth_password"] = password
    dut_host.copy(content=json.dumps(variant, indent=4), dest=CONFIG_LOAD_FILE, mode="0600")
    try:
        return dut_host.shell("sudo config load {} {}".format(options, CONFIG_LOAD_FILE), module_ignore_errors=True)
    finally:
        dut_host.shell("sudo rm -f " + CONFIG_LOAD_FILE, module_ignore_errors=True)


def set_key_file_readable(dut_host, readable):
    """master-key-manager reads the key file only in mode 0600: any other mode makes it unreadable.
    Mode 0000 does that without letting anyone else read the key."""
    dut_host.shell("sudo chmod {} {}".format("0600" if readable else "0000", MASTER_KEY_FILE))
    if readable:
        pytest_assert(is_root_access_only(dut_host, MASTER_KEY_FILE), "the key file mode was not restored")


def test_master_key_nhcli_config_load(setup):
    test_peerings = setup
    dut_host = test_peerings.duthost
    peering = test_peerings.peerings[0]
    peer = peering.eos_peer_addr

    if master_key_state_left(dut_host, MASTER_KEY_FILE):
        reset_master_key_state(dut_host, test_peerings.dut_asn, peering)

    log_step(1, "activate through nhcli: the running and saved config hold the password encrypted with the key")
    with dut_host.sonic_config_mode():
        result = dut_host.bgp_set_peer_password(test_peerings.dut_asn, peer, BGP_PASSWORD)
        pytest_assert(result.get("rc", 0) == 0, "Failed to set DUT-side BGP password: {}".format(result))
    _nhcli_master_key_apply(
        dut_host,
        ["encryption-key generate", "encryption-key encryption true"],
        "nhcli `encryption-key generate` + `encryption-key encryption true`",
    )
    key = active_key(read_key_file(dut_host))
    saved = load_json_file(dut_host, SAVED_CONFIG_DB)
    ciphertext = dut_host.bgp_get_peer_password(peer)
    pytest_assert(encrypted_with(ciphertext, key), "auth_password {!r} is not marked as encrypted with the "
                  "active key".format(ciphertext))
    pytest_assert(_peer_entry(saved, peer).get("auth_password") == ciphertext,
                  "{} does not hold the encrypted auth_password".format(SAVED_CONFIG_DB))
    pytest_assert(dut_host.master_key_manager.decrypt_string(ciphertext) == BGP_PASSWORD,
                  "auth_password {!r} does not decrypt to the password".format(ciphertext))

    log_step(2, "with the key file unreadable, a password write is refused and check-config fails")
    set_key_file_readable(dut_host, False)
    try:
        patch = [{"op": "add", "path": "/BGP_NEIGHBOR/default|{}/auth_password".format(peer),
                  "value": BGP_PASSWORD + "2"}]
        result = _apply_patch(dut_host, patch)
        pytest_assert(result["rc"] != 0, "the password write must be refused:\n{}".format(_output(result)))
        # The refusal a password write gets while the key file cannot be read.
        pytest_assert("cannot be read" in _output(result), _output(result))
        pytest_assert(dut_host.bgp_get_peer_password(peer) == ciphertext,
                      "the refused write changed the stored auth_password")

        result = dut_host.shell("sudo master-key-manager check-config -j {} -o /dev/null".format(SAVED_CONFIG_DB),
                                module_ignore_errors=True)
        pytest_assert(result["rc"] == 1 and "cannot be read" in _output(result), _output(result))

        # A value that differs from the stored one, so a load that went through would show.
        result = config_load_variant(dut_host, saved, peer, BGP_PASSWORD + "2")
        pytest_assert(result["rc"] != 0 and IGNORE_MISMATCH in _output(result), _output(result))
        pytest_assert(dut_host.bgp_get_peer_password(peer) == ciphertext,
                      "the refused load changed the stored auth_password")
    finally:
        set_key_file_readable(dut_host, True)

    log_step("2b", "a config encrypted with the active key is loaded as it is")
    result = config_load_variant(dut_host, saved, peer, ciphertext)
    pytest_assert(result["rc"] == 0, "config load failed:\n{}".format(_output(result)))
    pytest_assert(dut_host.bgp_get_peer_password(peer) == ciphertext, "the load changed the stored auth_password")

    log_step("2c", "a single write of a password encrypted with a key that is gone is refused, naming the key id")
    # The same ciphertext, naming a key id no key in the key file has.
    other_key = "$sonic$1$00000000$" + ciphertext.rsplit("$", 1)[1]
    pytest_assert(not encrypted_with(other_key, key), "the active key's id is 00000000")
    result = _apply_patch(dut_host, [{"op": "add", "path": "/BGP_NEIGHBOR/default|{}/auth_password".format(peer),
                                      "value": other_key}])
    # The refusal a single write gets for a password the key file has no key for.
    pytest_assert(result["rc"] != 0 and "with key 00000000" in _output(result), _output(result))
    pytest_assert(dut_host.bgp_get_peer_password(peer) == ciphertext, "the refused write changed auth_password")

    log_step("2d", "a single write of a clear password that starts with $sonic$ is refused")
    result = _apply_patch(dut_host, [{"op": "add", "path": "/BGP_NEIGHBOR/default|{}/auth_password".format(peer),
                                      "value": "$sonic$" + BGP_PASSWORD}])
    pytest_assert(result["rc"] != 0 and "must not start with $sonic$" in _output(result), _output(result))
    pytest_assert(dut_host.bgp_get_peer_password(peer) == ciphertext, "the refused write changed auth_password")

    log_step(3, "a config saved in clear is encrypted on load")
    result = config_load_variant(dut_host, saved, peer, BGP_PASSWORD)
    pytest_assert(result["rc"] == 0, "config load failed:\n{}".format(_output(result)))
    stored = dut_host.bgp_get_peer_password(peer)
    pytest_assert(encrypted_with(stored, key) and dut_host.master_key_manager.decrypt_string(stored) == BGP_PASSWORD,
                  "auth_password was not encrypted on load: {!r}".format(stored))

    log_step(4, "after deactivate, the config saved encrypted is decrypted on load")
    nhcli_deactivate_encryption(dut_host)
    result = config_load_variant(dut_host, saved, peer, ciphertext)
    pytest_assert(result["rc"] == 0, "config load failed:\n{}".format(_output(result)))
    pytest_assert(dut_host.bgp_get_peer_password(peer) == BGP_PASSWORD, "auth_password was not decrypted on load")

    log_step("4b", "with encryption off, a config saved in clear is loaded as it is")
    result = config_load_variant(dut_host, saved, peer, BGP_PASSWORD)
    pytest_assert(result["rc"] == 0, "config load failed:\n{}".format(_output(result)))
    pytest_assert(dut_host.bgp_get_peer_password(peer) == BGP_PASSWORD, "the load changed the plaintext auth_password")

    log_step(5, "a config encrypted with a key that is gone is refused, and loaded as stored only when asked")
    result = config_load_variant(dut_host, saved, peer, other_key)
    pytest_assert(result["rc"] != 0 and IGNORE_MISMATCH in _output(result), _output(result))
    pytest_assert(dut_host.bgp_get_peer_password(peer) == BGP_PASSWORD, "the refused load changed auth_password")
    marker = "master-key-config-load-{}".format(uuid.uuid4().hex[:8])
    dut_host.log_syslog_marker(marker, tag=MARKER_TAG)
    result = config_load_variant(dut_host, saved, peer, other_key, "-y " + IGNORE_MISMATCH)
    pytest_assert(result["rc"] == 0, "config load failed:\n{}".format(_output(result)))
    pytest_assert(dut_host.bgp_get_peer_password(peer) == other_key, "auth_password was not loaded as stored")
    # The warning a load logs for a password it leaves as stored.
    pytest_assert(dut_host.syslog_has_since(marker, "ciphertext the master key file has no key for", tag=MARKER_TAG),
                  "the password with no key was not logged")

    log_step(6, "with the key file unreadable, an nhcli password commit is refused")
    # Last, after every `config load`: a refused nhcli commit puts back the running config in
    # nhcli's own spelling of each key, and a later merge of a file in the other spelling would
    # leave both spellings, which nhcli then refuses to run on.
    result = config_load_variant(dut_host, saved, peer, ciphertext)
    pytest_assert(result["rc"] == 0, "config load failed:\n{}".format(_output(result)))
    # Encryption is off since step 4, so the load decrypted; re-activating encrypts it again.
    nhcli_activate_encryption(dut_host)
    stored = dut_host.bgp_get_peer_password(peer)
    pytest_assert(encrypted_with(stored, key), "re-activation did not encrypt auth_password: {!r}".format(stored))
    set_key_file_readable(dut_host, False)
    try:
        result = _nhcli_run_script(dut_host, [
            _auth_password_line("routing bgp neighbor default {}".format(peer), BGP_PASSWORD + "3"),
            "commit",
        ])
        pytest_assert(result["rc"] != 0, "the nhcli password commit must be refused:\n{}".format(_output(result)))
        # The refusal a commit gets when it writes a password while the key file cannot be read.
        pytest_assert("Refusing to write a password" in _output(result), _output(result))
        pytest_assert(dut_host.bgp_get_peer_password(peer) == stored,
                      "the refused nhcli commit changed the stored auth_password")
    finally:
        set_key_file_readable(dut_host, True)

    # Step 1 set the password on the DUT only, so the session is down until the reset clears it.
    reset_master_key_state(dut_host, test_peerings.dut_asn, peering)
    restart_bgp_and_wait_established(dut_host, peering.eos_device, peer)
    logger.info("test_master_key_nhcli_config_load complete")


# A cold boot logs kernel and platform ERRs that have nothing to do with the test.
@pytest.mark.disable_loganalyzer
def test_master_key_nhcli_config_load_cold_boot(setup, localhost):
    test_peerings = setup
    dut_host = test_peerings.duthost
    peering = test_peerings.peerings[0]
    peer = peering.eos_peer_addr

    if master_key_state_left(dut_host, MASTER_KEY_FILE):
        reset_master_key_state(dut_host, test_peerings.dut_asn, peering)

    log_step(1, "a plaintext password, then a key generated and activated through nhcli")
    with dut_host.sonic_config_mode():
        result = dut_host.bgp_set_peer_password(test_peerings.dut_asn, peer, BGP_PASSWORD)
        pytest_assert(result.get("rc", 0) == 0, "Failed to set DUT-side BGP password: {}".format(result))
    _nhcli_master_key_apply(
        dut_host,
        ["encryption-key generate", "encryption-key encryption true"],
        "nhcli `encryption-key generate` + `encryption-key encryption true`",
    )
    key = active_key(read_key_file(dut_host))
    saved = load_json_file(dut_host, SAVED_CONFIG_DB)
    ciphertext = dut_host.bgp_get_peer_password(peer)
    pytest_assert(_peer_entry(saved, peer).get("auth_password") == ciphertext and encrypted_with(ciphertext, key),
                  "{} does not hold auth_password encrypted with the active key".format(SAVED_CONFIG_DB))

    try:
        log_step(2, "a cold boot of a config saved with the password in clear encrypts it")
        in_clear = json.loads(json.dumps(saved))
        _peer_entry(in_clear, peer)["auth_password"] = BGP_PASSWORD
        dut_host.copy(content=json.dumps(in_clear, indent=4), dest=SAVED_CONFIG_DB, mode="0600")
        reboot(dut_host, localhost, reboot_type="cold")
        stored = dut_host.bgp_get_peer_password(peer)
        pytest_assert(encrypted_with(stored, key)
                      and dut_host.master_key_manager.decrypt_string(stored) == BGP_PASSWORD,
                      "the boot did not encrypt the password: {!r}".format(stored))
        on_disk = load_json_file(dut_host, SAVED_CONFIG_DB)
        pytest_assert(_peer_entry(on_disk, peer)["auth_password"] == BGP_PASSWORD,
                      "the boot changed {}".format(SAVED_CONFIG_DB))
        leftovers = dut_host.shell("ls /tmp/config_db.checked.* 2>/dev/null", module_ignore_errors=True)["stdout"]
        pytest_assert(not leftovers.strip(), "the boot left its checked copy behind: {}".format(leftovers))

        log_step(3, "with the key file unreadable, a cold boot loads the saved config as stored and logs it")
        dut_host.copy(content=json.dumps(saved, indent=4), dest=SAVED_CONFIG_DB, mode="0600")
        set_key_file_readable(dut_host, False)
        reboot(dut_host, localhost, reboot_type="cold")
        pytest_assert(dut_host.bgp_get_peer_password(peer) == ciphertext, "auth_password was not loaded as stored")
        # docker_image_ctl.j2's fallback when check-config fails.
        logged = dut_host.shell("sudo grep -c 'Loading {} as stored' /var/log/syslog".format(SAVED_CONFIG_DB),
                                module_ignore_errors=True)["stdout"].strip()
        pytest_assert(logged not in ("", "0"), "the boot did not log why the config was loaded as stored")
    finally:
        if dut_host.is_file_existed(MASTER_KEY_FILE):
            set_key_file_readable(dut_host, True)

    # Step 1 set the password on the DUT only, so the session is down until the reset clears it.
    reset_master_key_state(dut_host, test_peerings.dut_asn, peering)
    restart_bgp_and_wait_established(dut_host, peering.eos_device, peer)
    logger.info("test_master_key_nhcli_config_load_cold_boot complete")


def _skip_unless_status_verify_supported(dut_host):
    result = dut_host.shell("sudo master-key-manager status --verify", module_ignore_errors=True)
    if result["rc"] != 0 and "--verify" in result["stderr"]:
        _skip("master-key-manager on this image has no `status --verify` (private-sonic-buildimage#12063)")
    if _find_value(nhcli_encryption_key_status_json(dut_host), "Undecryptable Fields") is None:
        _skip("show encryption-key status on this image has no Undecryptable Fields (sonic-nhcli#906)")


def restore_key_b_copy(dut_host):
    """Put test_master_key_nhcli_stale_key_restore's key B copy, if there is one, back over the key file."""
    key_b_copy = KEY_FILE_COPY.format("b")
    if dut_host.shell("sudo test -f " + key_b_copy, module_ignore_errors=True)["rc"] != 0:
        return
    if dut_host.shell("sudo cp -a {} {}".format(key_b_copy, MASTER_KEY_FILE), module_ignore_errors=True)["rc"] != 0:
        logger.warning("Failed to restore %s from %s", MASTER_KEY_FILE, key_b_copy)


def assert_undecryptable_fields(dut_host, count):
    status = get_registry_status(dut_host, verify=True)
    pytest_assert(status is not None, "master-key-manager status --verify failed; its stderr is in the log")
    pytest_assert(status["enabled"] is True, "encryption must stay enabled: {}".format(status))
    pytest_assert(status.get("undecryptable_fields") == count,
                  "master-key-manager status must report {} undecryptable field(s): {}".format(count, status))
    shown = nhcli_encryption_key_status_json(dut_host)
    pytest_assert(str(_find_value(shown, "Encryption")).lower() == "true",
                  "show encryption-key status must keep encryption enabled: {}".format(shown))
    pytest_assert(str(_find_value(shown, "Undecryptable Fields")) == str(count),
                  "show encryption-key status must report {} undecryptable field(s): {}".format(count, shown))
    return status


def test_master_key_nhcli_stale_key_restore(setup):
    test_peerings = setup
    dut_host = test_peerings.duthost
    peering = test_peerings.peerings[0]
    eos_dev = peering.eos_device
    remote_addr = peering.eos_peer_addr
    key_a_copy = KEY_FILE_COPY.format("a")
    key_b_copy = KEY_FILE_COPY.format("b")
    _skip_unless_status_verify_supported(dut_host)

    if master_key_state_left(dut_host, MASTER_KEY_FILE):
        reset_master_key_state(dut_host, test_peerings.dut_asn, peering)

    try:
        log_step(1, "BGP password on both sides, then generate and activate key A and keep a copy of the key file")
        with dut_host.sonic_config_mode():
            result = dut_host.bgp_set_peer_password(test_peerings.dut_asn, remote_addr, BGP_PASSWORD)
            pytest_assert(result.get("rc", 0) == 0, "Failed to set DUT-side BGP password: {}".format(result))
        eos_dev.bgp_set_peer_password(peering.eos_asn, peering.dut_peer_addr, BGP_PASSWORD)
        restart_bgp_and_wait_established(dut_host, eos_dev, remote_addr)
        _nhcli_master_key_apply(
            dut_host,
            ["encryption-key generate", "encryption-key encryption true"],
            "nhcli `encryption-key generate` + `encryption-key encryption true`",
        )
        key_a = active_key(read_key_file(dut_host))
        dut_host.shell("sudo cp -a {} {}".format(MASTER_KEY_FILE, key_a_copy))

        log_step(2, "rotate to key B and keep a copy of that key file")
        _nhcli_master_key_apply(
            dut_host,
            ["encryption-key generate", "encryption-key encryption true"],
            "nhcli `encryption-key generate` + `encryption-key encryption true` (rotate to key B)",
        )
        pytest_assert(active_key(read_key_file(dut_host)) != key_a, "the rotation must activate a new key")
        dut_host.shell("sudo cp -a {} {}".format(MASTER_KEY_FILE, key_b_copy))
        ciphertext = dut_host.bgp_get_peer_password(remote_addr)
        pytest_assert(dut_host.master_key_manager.decrypt_string(ciphertext) == BGP_PASSWORD,
                      "auth_password {!r} does not decrypt with key B".format(ciphertext))
        status = assert_undecryptable_fields(dut_host, 0)
        pytest_assert(status["config_db_mismatch"] is None,
                      "every registered secret must be stored under key B: {}".format(status))
        # So key A can decrypt none of them. The raw dump keeps composite row keys (VRF|peer) as
        # master-key-manager sees them.
        stale = registered_secret_count(
            status, json.loads(dut_host.shell("sonic-cfggen -d --print-data", verbose=False)["stdout"]))

        log_step(3, "restore the key A file: the password no longer decrypts and both status reads say so")
        dut_host.shell("sudo cp -a {} {}".format(key_a_copy, MASTER_KEY_FILE))
        pytest_assert(active_key(read_key_file(dut_host)) == key_a, "the restored key file is not key A")
        pytest_assert(dut_host.master_key_manager.decrypt_string(ciphertext) is None,
                      "auth_password must not decrypt with the restored key A")
        assert_undecryptable_fields(dut_host, stale)

        log_step(4, "restore the key B file: the password decrypts again and both status reads are clean")
        dut_host.shell("sudo cp -a {} {}".format(key_b_copy, MASTER_KEY_FILE))
        pytest_assert(dut_host.master_key_manager.decrypt_string(ciphertext) == BGP_PASSWORD,
                      "auth_password {!r} does not decrypt with key B restored".format(ciphertext))
        assert_undecryptable_fields(dut_host, 0)
        restart_bgp_and_wait_established(dut_host, eos_dev, remote_addr)
    finally:
        # Put key B back whatever failed, so the cleanup can still deactivate; then drop the copies.
        try:
            restore_key_b_copy(dut_host)
        finally:
            dut_host.shell("sudo rm -f {} {}".format(key_a_copy, key_b_copy), module_ignore_errors=True)

    leftovers = dut_host.shell("ls {} 2>/dev/null".format(KEY_FILE_COPY.format("*")),
                               module_ignore_errors=True)["stdout"]
    pytest_assert(not leftovers.strip(), "the case left key file copies behind: {}".format(leftovers))
    logger.info("test_master_key_nhcli_stale_key_restore complete")


def test_master_key_nhcli_password_patch_files_removed(setup):
    dut_host = setup.duthost
    leftover, benign, fifo = ("/tmp/tmp.master_key_" + kind for kind in ("leftover", "benign", "fifo"))
    dut_host.copy(content=BGP_PASSWORD, dest=leftover)
    dut_host.shell("sudo rm -f {1}; sudo touch {0}; sudo mkfifo {1}".format(benign, fifo))
    try:
        remove_password_patch_files(dut_host)
        pytest_assert(
            dut_host.shell("test ! -e {} -a -f {} -a -p {}".format(leftover, benign, fifo),
                           module_ignore_errors=True)["rc"] == 0,
            "the cleanup must remove only the /tmp/tmp.* file holding the BGP password")
    finally:
        dut_host.shell("sudo rm -f {} {} {}".format(leftover, benign, fifo))


def test_master_key_nhcli_key_file_owner(setup):
    test_peerings = setup
    dut_host = test_peerings.duthost
    entry_path, dut_peer = _leak_probe_entry(False)
    login_user = dut_host.shell(_as_login_user("id -un"))["stdout"].strip()

    if master_key_state_left(dut_host, MASTER_KEY_FILE):
        reset_master_key_state(dut_host, test_peerings.dut_asn, test_peerings.peerings[0])

    log_step(1, "generate and activate a key, then commit a password on the dummy neighbor")
    _nhcli_master_key_apply(
        dut_host,
        ["encryption-key generate", "encryption-key encryption true"],
        "nhcli `encryption-key generate` + `encryption-key encryption true`",
    )
    pytest_assert(is_root_access_only(dut_host, MASTER_KEY_FILE),
                  "{} is not root-owned 0600 after nhcli generated it".format(MASTER_KEY_FILE))

    try:
        result = _nhcli_run_script(dut_host, _leak_probe_lines(False, BGP_PASSWORD) + ["commit"])
        _assert_password_encrypted(dut_host, dut_peer, BGP_PASSWORD, result, "nhcli commit", saved=False)
        ciphertext = dut_host.bgp_get_peer_password(dut_peer)

        try:
            log_step(2, "back up the key file as {} and put it back with sudo mv".format(login_user))
            # umask 077 keeps the copy 0600, as the key file is; `mv` keeps the copy's owner.
            dut_host.shell(_as_login_user("umask 077 && sudo cat {0} > ~/{1} && sudo mv ~/{1} {0}".format(
                MASTER_KEY_FILE, KEY_FILE_BACKUP)))
            key_stat = dut_host.stat(path=MASTER_KEY_FILE)["stat"]
            pytest_assert(key_stat["pw_name"] == login_user and key_stat["mode"] == "0600",
                          "{} is {} {}, not {} 0600: the restore did not reproduce the trigger".format(
                              MASTER_KEY_FILE, key_stat["pw_name"], key_stat["mode"], login_user))

            log_step(3, "master-key-manager refuses the key file, naming its owner")
            result = dut_host.shell("sudo master-key-manager encrypt --string probe", module_ignore_errors=True)
            pytest_assert(result["rc"] != 0, "encrypt used a key file owned by {}:\n{}".format(
                login_user, _output(result)))
            # sonic-py-common master_key_manager.py, MasterKeyManager._load_locked().
            expected = "Master key file {} owner error: expected root, found {}".format(MASTER_KEY_FILE, login_user)
            pytest_assert(expected in _output(result), "encrypt did not report the owner:\n{}".format(_output(result)))

            log_step(4, "GCU and nhcli password writes are refused, and the stored ciphertext is unchanged")
            patch_path = "/BGP_NEIGHBOR/default|{}/auth_password".format(dut_peer)
            new_password = BGP_PASSWORD + "2"
            patch = [{"op": "replace", "path": patch_path, "value": new_password}]
            result = _apply_patch(dut_host, patch)
            output = _output(result).replace(new_password, REDACTED).replace(BGP_PASSWORD, REDACTED)
            pytest_assert(result["rc"] != 0, "the GCU password write must be refused:\n{}".format(output))
            # sonic-utilities utilities_common/master_key_check.py, check_host_patch().
            pytest_assert("cannot be read" in output, output)

            result = _nhcli_run_script(dut_host, [_auth_password_line(entry_path, BGP_PASSWORD + "3"), "commit"])
            output = _output(result).replace(BGP_PASSWORD + "3", REDACTED).replace(BGP_PASSWORD, REDACTED)
            pytest_assert(result["rc"] != 0, "the nhcli password commit must be refused:\n{}".format(output))
            # sonic-utilities utilities_common/master_key_check.py, _write_as_stored().
            pytest_assert("Refusing to write a password" in output, output)
            pytest_assert(dut_host.bgp_get_peer_password(dut_peer) == ciphertext,
                          "a refused write changed the stored auth_password")
        finally:
            dut_host.shell(_as_login_user("rm -f ~/{}".format(KEY_FILE_BACKUP)), module_ignore_errors=True)
            dut_host.shell("sudo chown root:root " + MASTER_KEY_FILE, module_ignore_errors=True)

        log_step(5, "once owned by root again, the key file is used for reads and writes")
        pytest_assert(is_root_access_only(dut_host, MASTER_KEY_FILE),
                      "{} is not root-owned 0600 after the chown".format(MASTER_KEY_FILE))
        pytest_assert(dut_host.master_key_manager.decrypt_string(ciphertext) == BGP_PASSWORD,
                      "the stored auth_password does not decrypt with the root-owned key file")
        result = _apply_patch(dut_host, patch)
        _assert_password_encrypted(dut_host, dut_peer, new_password, result, "config apply-patch", saved=False)
    finally:
        _delete_leak_probe_entry(dut_host, entry_path, dut_peer)

    logger.info("test_master_key_nhcli_key_file_owner complete")
