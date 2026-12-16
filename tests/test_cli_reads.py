"""Read-only command routing, JSON output and error behavior with no network."""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import asdict
from typing import Any
from unittest.mock import MagicMock, create_autospec

import pytest

from tplink_smbcloud import (
    LAG,
    VLAN,
    Device,
    DeviceError,
    DHCPSnooping,
    LAGCapacity,
    LoopDetection,
    NetworkInterface,
    Port,
    PortHistory,
    SMBCloud,
    SpeedPoint,
    Switch,
    VLANMode,
    cli,
    summarize_poe,
)

PROJECT = ["--project-id", "P1"]
ENTERPRISE = ["--enterprise-id", "E1"]
TARGET = [*PROJECT, "--device-id", "0012"]
PORT = Port(4, True, "up", "on", 3.5, 20.0, "1000M", comment="演示 AP", up_mbps=1.25)
VLAN_ROW = VLAN(12, "Lab", (1,), (2, 3))


@pytest.fixture(autouse=True)
def cloud(monkeypatch: pytest.MonkeyPatch) -> Iterator[MagicMock]:
    client = create_autospec(SMBCloud, instance=True, spec_set=True)
    switch = create_autospec(Switch, instance=True, spec_set=True)
    client.switch.return_value = switch
    factory = MagicMock()
    factory.return_value.__enter__.return_value = client
    monkeypatch.setattr(SMBCloud, "from_env", factory)
    yield client
    switch.repower.assert_not_called()


def read(capsys: pytest.CaptureFixture[str], argv: list[str]) -> Any:
    assert cli.main(argv) == 0
    output = capsys.readouterr()
    assert output.err == ""
    assert len(output.out.splitlines()) == 1
    message = json.loads(output.out)
    assert message == {"ok": True, "command": argv[0], "data": message["data"]}
    return message["data"]


@pytest.mark.parametrize(
    ("flags", "online"), [([], None), (["--offline"], False), (["--online"], True)]
)
def test_find_filters(
    cloud: MagicMock, capsys: pytest.CaptureFixture[str], flags: list[str], online: bool | None
) -> None:
    device = Device("0012", "测试交换机", "SWITCH", 2 if online is None else int(online))
    cloud.find_devices.return_value = [device]
    filters = ["--name", "交换机", "--ip", "192.0.2.1", "--mac", "02:00:00:00:00:01"]
    result = read(capsys, ["find", *TARGET, *ENTERPRISE, *filters, *flags])
    cloud.find_devices.assert_called_once_with(
        project_id="P1",
        enterprise_id="E1",
        device_id="0012",
        name="交换机",
        ip="192.0.2.1",
        mac="02:00:00:00:00:01",
        online=online,
    )
    assert result == [{**asdict(device), "online": online}]
    cloud.switch.assert_not_called()


def test_find_without_scope(cloud: MagicMock, capsys: pytest.CaptureFixture[str]) -> None:
    cloud.find_devices.return_value = []
    assert read(capsys, ["find"]) == []
    cloud.find_devices.assert_called_once_with(
        project_id=None,
        enterprise_id=None,
        device_id=None,
        name=None,
        ip=None,
        mac=None,
        online=None,
    )


@pytest.mark.parametrize(
    ("argv", "method", "target", "options", "data"),
    [
        (["project", *PROJECT], "get_project_details", "P1", {}, {"device_count": 7}),
        (["regions", *PROJECT], "get_regions", "P1", {}, [{"region_id": "R1"}]),
        (
            ["overview", *PROJECT, *ENTERPRISE],
            "get_device_overview",
            "P1",
            {"enterprise_id": "E1"},
            {"by_type": [{"device_type": "SWITCH", "offline_count": 2}]},
        ),
        (["unread-count", *ENTERPRISE], "get_unread_count", "E1", {}, 0),
        (
            ["alarms", *ENTERPRISE],
            "get_alarms",
            "E1",
            {"device_id": None, "unread_only": False, "start": 0, "limit": 10},
            {"list": [], "total": 0},
        ),
        (
            [
                "alarms",
                *ENTERPRISE,
                "--device-id",
                "0012",
                "--unread",
                "--start",
                "2",
                "--limit",
                "1",
            ],
            "get_alarms",
            "E1",
            {"device_id": "0012", "unread_only": True, "start": 2, "limit": 1},
            {"list": [{"device_id": "0012", "read_mark": 0}], "total": 3},
        ),
        (
            ["poe-switches", *PROJECT, "--group-id", "G1"],
            "get_poe_switches",
            "P1",
            {"group_id": "G1"},
            [{"power_w": None, "online": False}],
        ),
        (
            ["poe-count", *PROJECT],
            "get_poe_switch_count",
            "P1",
            {"group_id": None},
            {"online_count": 3, "offline_count": 1},
        ),
    ],
)
def test_cloud_reads(
    cloud: MagicMock,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
    method: str,
    target: str,
    options: dict[str, object],
    data: object,
) -> None:
    query = getattr(cloud, method)
    query.return_value = data
    assert read(capsys, argv) == data
    query.assert_called_once_with(target, **options)
    cloud.switch.assert_not_called()


@pytest.mark.parametrize(
    ("command", "method", "point"),
    [
        ("poe-power-history", "get_poe_power_history", {"ts": 42, "power_w": 0.0}),
        (
            "poe-count-history",
            "get_poe_count_history",
            {"ts": 42, "high_count": None, "normal_count": 0},
        ),
    ],
)
@pytest.mark.parametrize(
    ("options", "mode", "group"),
    [([], "day", None), (["--mode", "halfday", "--group-id", "G1"], "halfday", "G1")],
)
def test_project_history(
    cloud: MagicMock,
    capsys: pytest.CaptureFixture[str],
    command: str,
    method: str,
    point: dict[str, object],
    options: list[str],
    mode: str,
    group: str | None,
) -> None:
    query = getattr(cloud, method)
    data = {"mode": mode, "end_ts": 45, "points": [point]}
    query.return_value = data
    assert read(capsys, [command, *PROJECT, *options]) == data
    query.assert_called_once_with("P1", mode, group_id=group)
    cloud.switch.assert_not_called()


@pytest.mark.parametrize(
    ("command", "method", "result"),
    [
        ("details", "get_details", {"device_id": "0012"}),
        ("capabilities", "get_capabilities", {"port": {"pl_capability": {"support": "1"}}}),
        ("check-update", "check_update", {"available": False, "version": None}),
        ("poe-summary", "get_poe_summary", summarize_poe([PORT])),
        ("vlan-mode", "get_vlan_mode", VLANMode("802.1q_vlan")),
        ("vlans", "get_vlans", [VLAN_ROW]),
        ("lags", "get_lags", [LAG(1, (3, 4))]),
        ("lag-capacity", "get_lag_capacity", LAGCapacity(8)),
        ("dhcp-snooping", "get_dhcp_snooping", DHCPSnooping(True, (1,), (2,), (), ())),
        ("loop-detection", "get_loop_detection", LoopDetection(False)),
        ("interfaces", "get_interfaces", [NetworkInterface("dhcp", None, None, None, 12)]),
    ],
)
def test_switch_reads(
    cloud: MagicMock,
    capsys: pytest.CaptureFixture[str],
    command: str,
    method: str,
    result: object,
) -> None:
    query = getattr(cloud.switch.return_value, method)
    query.return_value = result
    assert read(capsys, [command, *TARGET]) == json.loads(json.dumps(result, default=asdict))
    cloud.switch.assert_called_once_with("P1", "0012")
    query.assert_called_once_with()


def test_one_vlan(cloud: MagicMock, capsys: pytest.CaptureFixture[str]) -> None:
    switch = cloud.switch.return_value
    switch.get_vlan.return_value = VLAN_ROW
    assert read(capsys, ["vlans", *TARGET, "--vid", "12"]) == {
        "vid": 12,
        "name": "Lab",
        "tagged_ports": [1],
        "untagged_ports": [2, 3],
    }
    switch.get_vlan.assert_called_once_with(12)
    switch.get_vlans.assert_not_called()


def test_detailed_ports(cloud: MagicMock, capsys: pytest.CaptureFixture[str]) -> None:
    switch = cloud.switch.return_value
    switch.get_ports.return_value = [PORT]
    switch.get_poe_status.return_value = PORT
    argv = ["ports", *TARGET, "--detailed"]
    assert read(capsys, argv) == [asdict(PORT)]
    assert read(capsys, [*argv, "--port", "4"]) == asdict(PORT)
    switch.get_ports.assert_called_once_with(detailed=True)
    switch.get_poe_status.assert_called_once_with(4, detailed=True)


@pytest.mark.parametrize(("flags", "mode"), [([], "day"), (["--mode", "week"], "week")])
def test_port_history(
    cloud: MagicMock, capsys: pytest.CaptureFixture[str], flags: list[str], mode: str
) -> None:
    history = cloud.switch.return_value.get_port_history
    history.return_value = PortHistory(4, mode, 45, (SpeedPoint(42, 12.5, None),))
    assert read(capsys, ["port-history", *TARGET, "--port", "4", *flags]) == {
        "port_id": 4,
        "mode": mode,
        "end_ts": 45,
        "points": [{"ts": 42, "up_kbytes_s": 12.5, "down_kbytes_s": None}],
    }
    history.assert_called_once_with(4, mode)


@pytest.mark.parametrize(
    "argv",
    [
        ["find", "--offline", "--online"],
        ["alarms", "--unread"],
        ["alarms", *ENTERPRISE, "--limit", "bad"],
        ["port-history", *TARGET],
        ["port-history", *TARGET, "--port", "4", "--mode", "month"],
        ["poe-count-history", *PROJECT, "--mode", "month"],
        ["poe-power-history", *PROJECT, "--group-id", ""],
        ["ports", *TARGET, "--detailed", "--execute"],
        ["vlans", *TARGET, "--vid", "2", "--vid", "3"],
        ["poe-summary", *TARGET, "--execute"],
        ["check-update", *TARGET, "--execute"],
    ],
)
def test_bad_read_never_opens_a_session(
    argv: list[str], cloud: MagicMock, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(argv) == 2
    streams = capsys.readouterr()
    assert streams.out == ""
    message = json.loads(streams.err)
    assert message["ok"] is False
    assert message["error"]["type"] in {"UsageError", "ValueError"}
    assert isinstance(SMBCloud.from_env, MagicMock)
    SMBCloud.from_env.assert_not_called()


def test_read_failure_stays_read_only(cloud: MagicMock, capsys: pytest.CaptureFixture[str]) -> None:
    switch = cloud.switch.return_value
    switch.get_poe_status.side_effect = DeviceError("No such port", code=-1)
    assert cli.main(["ports", *TARGET, "--port", "4", "--detailed"]) == 4
    switch.get_poe_status.assert_called_once_with(4, detailed=True)
    output = capsys.readouterr()
    assert output.out == ""
    result = json.loads(output.err)
    assert result["ok"] is False
    assert result["error"]["type"] == "DeviceError"
    assert result["error"]["code"] == -1
