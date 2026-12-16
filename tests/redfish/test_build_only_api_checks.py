"""Build-only scratch checks: print raw Redfish bodies for issues 68, 43, 47, 35, 66."""
import json
import logging

import pytest

pytestmark = [pytest.mark.topology('bmc')]
logger = logging.getLogger(__name__)


def _show(client, path):
    r = client.get(path)
    body = r.text
    logger.info("RAW GET %s -> %s\n%s", path, r.status_code, body)
    print("RAW GET {} -> {}\n{}".format(path, r.status_code, body))
    return r.status_code, (json.loads(body) if body.strip().startswith("{") else {})


def test_issue68_no_serial_console(redfish_client):
    code, body = _show(redfish_client, "/redfish/v1/Systems/system")
    assert code == 200
    assert "SerialConsole" not in body


def test_issue43_system_serial(redfish_client, bmc_exec):
    code, body = _show(redfish_client, "/redfish/v1/Systems/system")
    out, _, _ = bmc_exec("redis-cli -n 6 keys 'SWITCH_HOST*'; redis-cli -n 6 hgetall 'SWITCH_HOST_INFO|switch' 2>&1 | head -20")
    print("STATE_DB: " + out)
    assert code == 200
    assert body.get("SerialNumber") not in (None, "", "Unknown"), body.get("SerialNumber")


def test_issue47_leak_single_read(redfish_client):
    for p in ("/redfish/v1/Chassis", "/redfish/v1/Chassis/chassis/ThermalSubsystem/LeakDetection"):
        _show(redfish_client, p)


def test_issue35_chassis_type(redfish_client):
    code, body = _show(redfish_client, "/redfish/v1/Chassis/chassis")
    assert code == 200
    assert body.get("ChassisType") == "RackMount", body.get("ChassisType")


def test_issue66_fw_inventory(redfish_client):
    code, col = _show(redfish_client, "/redfish/v1/UpdateService/FirmwareInventory")
    assert code == 200
    for m in col.get("Members", []):
        _show(redfish_client, m["@odata.id"])
