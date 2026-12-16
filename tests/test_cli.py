"""CLI contract tests. No credentials, cloud access or writes to a switch."""

from __future__ import annotations

import io
import json
import runpy
from typing import Any, Literal
from unittest.mock import MagicMock

import httpx
import pytest

from tplink_smbcloud import PoeRecoveryReason, PoeRecoveryResult, RepowerResult, SMBCloud, cli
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
RECOVER = ["recover-poe", *TARGET, "--port", "3"]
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


@pytest.mark.parametrize("minimum", [0.0, 1.25])
def test_repower_with_threshold(
    minimum: float, capsys: pytest.CaptureFixture[str], factory: MagicMock, cloud: MagicMock
) -> None:
    argv = [*REPOWER, "--port", "7", "--min-power-w", str(minimum)]
    assert success(capsys, argv) == {
        "project_id": "P1",
        "device_id": "D1",
        "ports": [3, 7],
        "min_power_w": minimum,
        "execute": False,
    }
    factory.assert_not_called()
    switch = cloud.switch.return_value
    switch.repower.return_value = RepowerResult("P1", "D1", (3, 7), accepted=True)
    result = success(capsys, [*argv, "--execute"])
    assert result["execute"] is True and result["accepted"] is True
    switch.repower.assert_called_once_with([3, 7], min_power_w=minimum)
    switch.recover_poe.assert_not_called()


@pytest.mark.parametrize(
    ("options", "minimum"), [([], 1.0), (["--min-power-w", "0"], 0.0), (["--min-power-w=2.5"], 2.5)]
)
def test_recovery_preview(
    options: list[str], minimum: float, capsys: pytest.CaptureFixture[str], factory: MagicMock
) -> None:
    assert success(capsys, [*RECOVER, *options]) == {
        "project_id": "P1",
        "device_id": "D1",
        "port_id": 3,
        "min_power_w": minimum,
        "execute": False,
    }
    factory.assert_not_called()


@pytest.mark.parametrize("command", ["repower", "recover-poe"])
def test_highest_valid_port_is_preserved(
    command: str, capsys: pytest.CaptureFixture[str], factory: MagicMock
) -> None:
    data = success(capsys, [command, *TARGET, "--port", "65535"])
    if command == "repower":
        assert data["ports"] == [65535]
    else:
        assert data["port_id"] == 65535
    factory.assert_not_called()


@pytest.mark.parametrize(
    ("action", "state", "watts", "verified", "reason"),
    [
        ("repower", "on", 4.2, False, None),
        ("enable", "off", 0.0, True, None),
        ("skipped", "on", None, False, "missing_power"),
    ],
)
@pytest.mark.parametrize(("options", "minimum"), [([], 1.0), (["--min-power-w", "0"], 0.0)])
def test_recovery_result(
    action: Literal["repower", "enable", "skipped"],
    state: str,
    watts: float | None,
    verified: bool,
    reason: PoeRecoveryReason | None,
    options: list[str],
    minimum: float,
    capsys: pytest.CaptureFixture[str],
    cloud: MagicMock,
) -> None:
    switch = cloud.switch.return_value
    switch.recover_poe.return_value = PoeRecoveryResult(
        "P1", "D1", 3, state, watts, action, action != "skipped", verified, reason
    )
    assert success(capsys, [*RECOVER, *options, "--execute"]) == {
        "project_id": "P1",
        "device_id": "D1",
        "port_id": 3,
        "poe_state": state,
        "power_w": watts,
        "action": action,
        "accepted": action != "skipped",
        "verified": verified,
        "reason": reason,
        "execute": True,
    }
    cloud.switch.assert_called_once_with("P1", "D1")
    switch.recover_poe.assert_called_once_with(3, min_power_w=minimum)
    switch.repower.assert_not_called()
    switch.set_poe.assert_not_called()


@pytest.mark.parametrize(
    ("poe_bits", "raw_power", "state", "watts", "reason"),
    [
        (0, "-1", "unsupported", None, "unsupported"),
        (1, "-1", "unknown", None, "unknown"),
        (1, "0", "unknown", 0.0, "unknown"),
        (1, "35", "unknown", 3.5, "unknown"),
        (2, "-1", "off", None, "missing_power"),
        (3, "9", "on", 0.9, "below_threshold"),
    ],
)
def test_skipped_recovery_exits_zero_after_one_port_read(
    poe_bits: int,
    raw_power: str,
    state: str,
    watts: float | None,
    reason: PoeRecoveryReason,
    capsys: pytest.CaptureFixture[str],
    factory: MagicMock,
) -> None:
    # Exercise the real SDK decision and CLI serialization without a physical switch.
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path == "/tums/account/v1/login":
            return httpx.Response(
                200, json={"error_code": 0}, headers={"Set-Cookie": "SESSIONID=test; Path=/"}
            )
        assert json.loads(request.content)["param"] == {
            "method": "get",
            "port": {"table": "pl", "para": {"start": 2, "end": 3}},
        }
        word = (1 << 18) | (poe_bits << 14)
        row = {"pl_3": f"3;1;0;154;{raw_power};0;0;{word}"}
        device = {"error_code": 0, "port": {"count": {"pl": 8}, "pl": [row]}}
        return httpx.Response(200, json={"error_code": 0, "result": {"responseData": device}})

    factory.return_value = SMBCloud("u", "p", transport=httpx.MockTransport(handler))
    assert success(capsys, [*RECOVER, "--execute"]) == {
        "project_id": "P1",
        "device_id": "D1",
        "port_id": 3,
        "poe_state": state,
        "power_w": watts,
        "action": "skipped",
        "accepted": False,
        "verified": False,
        "reason": reason,
        "execute": True,
    }
    assert calls == ["/tums/account/v1/login", "/tums/devConfig/v1/passthroughWithTimeout"]


@pytest.mark.parametrize("command", [REPOWER, RECOVER])
@pytest.mark.parametrize(
    "minimum",
    [
        "-0.5",
        "nan",
        "inf",
        "-inf",
        "1e999",
        "1e-500",
        "-1e-500",
        "1.0000000000000001",
        "secret-input",
        "",
    ],
)
@pytest.mark.parametrize("execute", [False, True])
def test_bad_power_threshold_is_rejected_locally(
    command: list[str],
    minimum: str,
    execute: bool,
    capsys: pytest.CaptureFixture[str],
    factory: MagicMock,
) -> None:
    argv = [*command, f"--min-power-w={minimum}"]
    assert cli.main([*argv, "--execute"] if execute else argv) == 2
    output = capsys.readouterr()
    assert output.out == "" and "secret-input" not in output.err
    assert json.loads(output.err)["ok"] is False
    factory.assert_not_called()


@pytest.mark.parametrize(
    ("error", "exit_code"),
    [
        (AuthenticationError("Login rejected"), 3),
        (DeviceError("Port unavailable"), 4),
        (CloudError("Rejected by cloud"), 4),
        (ProtocolError("Mismatched port ID"), 4),
        (RequestError("Cannot read port"), 4),
        (WriteOutcomeUnknown("Check the port"), 5),
    ],
)
def test_recovery_error_never_becomes_a_skip_or_fallback(
    error: Exception, exit_code: int, capsys: pytest.CaptureFixture[str], cloud: MagicMock
) -> None:
    switch = cloud.switch.return_value
    switch.recover_poe.side_effect = error
    assert cli.main([*RECOVER, "--execute"]) == exit_code
    output = capsys.readouterr()
    assert output.out == ""
    response = json.loads(output.err)
    assert response["ok"] is False and "data" not in response
    assert response["error"]["type"] == type(error).__name__
    switch.recover_poe.assert_called_once_with(3, min_power_w=1.0)
    switch.repower.assert_not_called()
    switch.set_poe.assert_not_called()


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


@pytest.mark.parametrize(
    "argv", [["--help"], ["--version"], ["repower", "--help"], ["recover-poe", "--help"]]
)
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
        ["recover-poe", *TARGET, "--execute"],
        ["recover-poe", *TARGET, "--port", "0", "--execute"],
        ["recover-poe", *TARGET, "--port", "65536", "--execute"],
        [*REPOWER, "--port", "65536", "--execute"],
        ["ports", *TARGET, "--port", "65536"],
        [*RECOVER, "--exec"],
        [*RECOVER, "--execute", "--execute"],
        [*RECOVER, "--execute", "--port", "3"],
        [*RECOVER, "--execute", "--port", "4"],
        [*RECOVER, "--execute", "--min-power", "0"],
        [*RECOVER, "--execute", "--min-power-w", "0", "--min-power-w", "2"],
        [*REPOWER, "--execute", "--min-power-w", "0", "--min-power-w", "2"],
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
