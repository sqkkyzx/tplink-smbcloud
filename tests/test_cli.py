"""CLI contract tests. No credentials, cloud access or writes to a switch."""

from __future__ import annotations

import io
import json
import runpy
from typing import Any
from unittest.mock import MagicMock

import pytest

from tplink_smbcloud import RepowerResult, SMBCloud, cli
from tplink_smbcloud.discovery import Device, Enterprise, Project
from tplink_smbcloud.errors import (
    AuthenticationError,
    CloudError,
    DeviceError,
    ProtocolError,
    RequestError,
    VerificationRequired,
    WriteOutcomeUnknown,
)
from tplink_smbcloud.ports import Port

TARGET = ["--project-id", "P1", "--device-id", "D1"]
REPOWER = ["repower", *TARGET, "--port", "3"]
PORT = Port(3, True, "up", "on", 6.4, 30.0, "1000M")


@pytest.fixture(autouse=True)
def factory(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    from_env = MagicMock()
    monkeypatch.setattr(SMBCloud, "from_env", from_env)
    return from_env


@pytest.fixture
def cloud(factory: MagicMock) -> MagicMock:
    instance = MagicMock()
    factory.return_value.__enter__.return_value = instance
    return instance


def success(capsys: pytest.CaptureFixture[str], argv: list[str]) -> Any:
    assert cli.main(argv) == 0
    streams = capsys.readouterr()
    assert streams.err == ""
    assert len(streams.out.splitlines()) == 1
    response = json.loads(streams.out)
    assert response == {"ok": True, "command": argv[0], "data": response["data"]}
    return response["data"]


def test_preview_is_offline(capsys: pytest.CaptureFixture[str], factory: MagicMock) -> None:
    data = success(capsys, [*REPOWER, "--port", "2", "--port", "3"])
    assert data == {"project_id": "P1", "device_id": "D1", "ports": [2, 3], "execute": False}
    factory.assert_not_called()


def test_demo_is_offline(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], factory: MagicMock
) -> None:
    monkeypatch.setattr("sys.argv", ["tplink-smbcloud", "demo"])
    with pytest.raises(SystemExit) as exit_info:
        runpy.run_module("tplink_smbcloud", run_name="__main__")
    assert exit_info.value.code == 0
    data = json.loads(capsys.readouterr().out)["data"]
    assert data["demo"] is True
    assert data["port"]["poe_state"] == "on"
    assert data["repower"]["ports"] == [data["port"]["port_id"]]
    assert data["repower"]["execute"] is False
    factory.assert_not_called()


@pytest.mark.parametrize("argv", [["--help"], ["--version"], ["repower", "--help"]])
def test_help_and_version(
    argv: list[str], capsys: pytest.CaptureFixture[str], factory: MagicMock
) -> None:
    with pytest.raises(SystemExit) as exit_info:
        cli.main(argv)
    assert exit_info.value.code == 0
    assert "tplink-smbcloud" in capsys.readouterr().out
    factory.assert_not_called()


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["bad-command"],
        ["enterprises", "--password", "secret-input"],
        ["status", "--device-id", ""],
        ["devices", "--project-id", " bad"],
        ["repower", *TARGET, "--execute"],
        [*REPOWER, "--exec"],
        [*REPOWER, "--execute=secret-input"],
        [*REPOWER, "--execute", "--device-id", "D2"],
        [*REPOWER, "--execute", "--project-id", "P2"],
        [*REPOWER, "--execute", "--port", "0"],
        [*REPOWER, "--execute", "--port", "-1"],
        [*REPOWER, "--execute", "--port", "1,2"],
        [*REPOWER, "--execute", "--port", "secret-input"],
        ["ports", *TARGET, "--port", "2", "--port", "3"],
    ],
)
def test_invalid_arguments_never_call_cloud(
    argv: list[str], capsys: pytest.CaptureFixture[str], factory: MagicMock
) -> None:
    assert cli.main(argv) == 2
    streams = capsys.readouterr()
    assert streams.out == ""
    assert "secret-input" not in streams.err
    response = json.loads(streams.err)
    assert response["ok"] is False
    assert response["error"]["type"] in {"UsageError", "ValueError"}
    assert response["error"]["code"] is None
    factory.assert_not_called()


def test_inventory(capsys: pytest.CaptureFixture[str], cloud: MagicMock) -> None:
    cloud.get_enterprises.return_value = [Enterprise("E1", "演示企业")]
    assert success(capsys, ["enterprises"]) == [{"enterprise_id": "E1", "name": "演示企业"}]
    cloud.get_projects.return_value = [Project("P1", "演示项目", "E1")]
    assert success(capsys, ["projects"])[0]["project_id"] == "P1"
    cloud.get_projects.assert_called_once_with(enterprise_id=None)
    success(capsys, ["projects", "--enterprise-id", "E1"])
    cloud.get_projects.assert_called_with(enterprise_id="E1")

    cloud.get_devices.return_value = [Device("D1", "演示设备", "SWITCH", 0, "P1")]
    data = success(capsys, ["devices", "--project-id", "P1", "--enterprise-id", "E1"])
    cloud.get_devices.assert_called_once_with("P1", enterprise_id="E1")
    assert data[0]["device_id"] == "D1" and data[0]["online"] is False


def test_chinese_name_with_ascii_output(monkeypatch: pytest.MonkeyPatch, cloud: MagicMock) -> None:
    cloud.get_enterprises.return_value = [Enterprise("E1", "演示企业")]
    buffer = io.BytesIO()
    output = io.TextIOWrapper(buffer, encoding="ascii", write_through=True)
    monkeypatch.setattr("sys.stdout", output)
    assert cli.main(["enterprises"]) == 0
    assert json.loads(buffer.getvalue())["data"][0]["name"] == "演示企业"


def test_unpaired_surrogate_in_cloud_name(
    capsys: pytest.CaptureFixture[str], cloud: MagicMock
) -> None:
    cloud.get_enterprises.return_value = [Enterprise("E1", "test\ud800")]
    assert success(capsys, ["enterprises"])[0]["name"] == "test\ud800"


@pytest.mark.parametrize(("status", "online"), [(0, False), (1, True), (2, None)])
def test_status(
    status: int, online: bool | None, capsys: pytest.CaptureFixture[str], cloud: MagicMock
) -> None:
    cloud.device.return_value = Device("D1", "示例设备", "SWITCH", status)
    data = success(capsys, ["status", "--device-id", "D1"])
    cloud.device.assert_called_once_with("D1")
    assert data["device_status"] == status and data["online"] is online


def test_ports(capsys: pytest.CaptureFixture[str], cloud: MagicMock) -> None:
    switch = cloud.switch.return_value
    switch.get_ports.return_value = [PORT]
    switch.get_poe_status.return_value = PORT
    data = success(capsys, ["ports", *TARGET])
    cloud.switch.assert_called_once_with("P1", "D1")
    assert data[0]["power_w"] == 6.4
    assert success(capsys, ["ports", *TARGET, "--port", "3"]) == data[0]
    switch.get_ports.assert_called_once_with()
    switch.get_poe_status.assert_called_once_with(3)
    switch.repower.assert_not_called()


def test_execute_once(capsys: pytest.CaptureFixture[str], cloud: MagicMock) -> None:
    write = cloud.switch.return_value.repower
    write.return_value = RepowerResult("P1", "D1", (3,), accepted=True)
    data = success(capsys, [*REPOWER, "--execute"])
    cloud.switch.assert_called_once_with("P1", "D1")
    write.assert_called_once_with([3])
    assert data == {
        "project_id": "P1",
        "device_id": "D1",
        "ports": [3],
        "execute": True,
        "accepted": True,
    }


@pytest.mark.parametrize(
    ("error", "exit_code"),
    [
        (ValueError("Missing credentials"), 2),
        (AuthenticationError("Login failed", code=-1), 3),
        (VerificationRequired("Check sign-in"), 3),
        (CloudError("Cloud error", code=-2), 4),
        (DeviceError("Device error", code=-3), 4),
        (ProtocolError("Missing response"), 4),
        (RequestError("Network error"), 4),
        (WriteOutcomeUnknown("Check the port before retrying"), 5),
    ],
)
def test_error_envelope_and_no_retry(
    error: Exception, exit_code: int, capsys: pytest.CaptureFixture[str], cloud: MagicMock
) -> None:
    write = cloud.switch.return_value.repower
    write.side_effect = error
    assert cli.main([*REPOWER, "--execute"]) == exit_code
    write.assert_called_once()
    streams = capsys.readouterr()
    assert streams.out == ""
    assert len(streams.err.splitlines()) == 1
    assert json.loads(streams.err) == {
        "ok": False,
        "error": {
            "type": type(error).__name__,
            "message": str(error),
            "code": getattr(error, "code", None),
        },
    }
