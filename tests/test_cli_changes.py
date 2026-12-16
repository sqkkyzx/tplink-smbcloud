"""Offline previews and explicit execution at the CLI boundary."""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import asdict
from typing import Any
from unittest.mock import MagicMock

import pytest

from tplink_smbcloud import SMBCloud, WriteOutcomeUnknown, cli
from tplink_smbcloud.changes import ChangeResult, plan_change

TARGET = ["--project-id", "P1", "--device-id", "0012"]
PORT = [*TARGET, "--port", "4"]


@pytest.fixture(autouse=True)
def factory(monkeypatch: pytest.MonkeyPatch) -> Iterator[MagicMock]:
    from_env = MagicMock()
    monkeypatch.setattr(SMBCloud, "from_env", from_env)
    yield from_env
    from_env.return_value.__enter__.return_value.switch.return_value.repower.assert_not_called()


@pytest.mark.parametrize(
    "command",
    [
        "set-poe",
        "set-port-enabled",
        "set-rate-limit",
        "clear-rate-limit",
        "set-port-comment",
        "rename-device",
    ],
)
def test_help_explains_preview(
    command: str, capsys: pytest.CaptureFixture[str], factory: MagicMock
) -> None:
    with pytest.raises(SystemExit) as info:
        cli.main([command, "--help"])
    assert info.value.code == 0
    help_text = " ".join(capsys.readouterr().out.split())
    assert "--execute" in help_text and "offline preview" in help_text
    assert ("--port" in help_text) == (command != "rename-device")
    factory.assert_not_called()


def test_single_direction_clear_preview(
    capsys: pytest.CaptureFixture[str], factory: MagicMock
) -> None:
    assert cli.main(["set-rate-limit", *PORT, "--egress-mbps", "0"]) == 0
    assert json.loads(capsys.readouterr().out)["data"] == {
        "project_id": "P1",
        "device_id": "0012",
        "action": "set-rate-limit",
        "port_id": 4,
        "changes": {"egress_limit_mbps": 0.0},
        "execute": False,
    }
    factory.assert_not_called()


@pytest.mark.parametrize("execute", [False, True], ids=["preview", "execute"])
@pytest.mark.parametrize(
    ("argv", "options"),
    [
        (["set-poe", *PORT, "--state", "off"], {"port_id": 4, "enabled": False}),
        (["set-poe", *PORT, "--state", "on"], {"port_id": 4, "enabled": True}),
        (["set-port-enabled", *PORT, "--state", "on"], {"port_id": 4, "enabled": True}),
        (["set-port-enabled", *PORT, "--state", "off"], {"port_id": 4, "enabled": False}),
        (
            ["set-rate-limit", *PORT, "--ingress-mbps", "10.500"],
            {"port_id": 4, "ingress_mbps": "10.500"},
        ),
        (
            ["set-rate-limit", *PORT, "--egress-mbps", "20"],
            {"port_id": 4, "egress_mbps": "20"},
        ),
        (
            ["set-rate-limit", *PORT, "--ingress-mbps", "10", "--egress-mbps", "50"],
            {"port_id": 4, "ingress_mbps": "10", "egress_mbps": "50"},
        ),
        (["clear-rate-limit", *PORT], {"port_id": 4}),
        (
            ["set-port-comment", *PORT, "--comment", "演示 AP"],
            {"port_id": 4, "comment": "演示 AP"},
        ),
        (["set-port-comment", *PORT, "--clear"], {"port_id": 4, "comment": ""}),
        (["rename-device", *TARGET, "--name", "演示交换机"], {"name": "演示交换机"}),
    ],
)
def test_change_plan_and_execution(
    argv: list[str],
    options: dict[str, Any],
    execute: bool,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    factory: MagicMock,
) -> None:
    plan = plan_change("P1", "0012", argv[0], **options)
    planner = MagicMock(wraps=plan_change)
    monkeypatch.setattr(cli, "plan_change", planner)
    cloud = factory.return_value.__enter__.return_value
    apply = cloud.switch.return_value.apply
    result = ChangeResult("P1", "0012", argv[0], plan.port_id, plan.changes, plan.changes, False)
    apply.return_value = result
    assert cli.main([*argv, "--execute"] if execute else argv) == 0
    output = capsys.readouterr()
    assert output.err == ""
    assert len(output.out.splitlines()) == 1
    assert json.loads(output.out) == {
        "ok": True,
        "command": argv[0],
        "data": {**(asdict(result) if execute else plan.to_dict()), "execute": execute},
    }
    planner.assert_called_once()
    assert planner.call_args.args == ("P1", "0012", argv[0])
    assert {k: v for k, v in planner.call_args.kwargs.items() if v is not None} == options
    if execute:
        factory.assert_called_once_with()
        cloud.switch.assert_called_once_with("P1", "0012")
        apply.assert_called_once_with(plan)
    else:
        factory.assert_not_called()
        apply.assert_not_called()


@pytest.mark.parametrize(
    "argv",
    [
        ["set-poe", *TARGET, "--state", "on"],
        ["set-poe", *PORT],
        ["set-poe", *PORT, "--state", "yes"],
        ["set-poe", *PORT, "--state", "off", "--state", "on"],
        ["set-port-enabled", *PORT, "--state", "off", "--port", "5"],
        ["set-port-enabled", *PORT, "--state", "on", "--device-id", "0023"],
        ["set-port-enabled", *PORT, "--state", "off", "--project-id", "P2"],
        ["set-port-enabled", *TARGET, "--port", "0", "--state", "off"],
        ["set-port-enabled", *TARGET, "--port", "1,2", "--state", "off"],
        ["set-rate-limit", *PORT],
        ["set-rate-limit", *PORT, "--ingress-mbps", "NaN"],
        ["set-rate-limit", *PORT, "--ingress-mbps", "10.0000"],
        ["set-rate-limit", *PORT, "--ingress-mbps", "1e2"],
        ["set-rate-limit", *PORT, "--egress-mbps", "-1"],
        ["set-rate-limit", *PORT, "--ingress-mbps", "10", "--ingress-mbps", "10"],
        ["set-rate-limit", *PORT, "--egress", "10"],
        ["clear-rate-limit", *PORT, "--ingress-mbps", "10"],
        ["clear-rate-limit", *PORT, "--execute=false"],
        ["clear-rate-limit", *PORT, "--execute"],
        ["clear-rate-limit", *PORT, "--exec"],
        ["clear-rate-limit", *TARGET],
        ["set-port-comment", *PORT],
        ["set-port-comment", *PORT, "--clear", "--comment", "Demo"],
        ["set-port-comment", *PORT, "--comment", ""],
        ["set-port-comment", *PORT, "--comment", "  "],
        ["set-port-comment", *PORT, "--comment", "A", "--comment", "B"],
        ["set-port-comment", *PORT, "--clear", "--clear"],
        ["set-port-comment", *PORT, "--cle"],
        ["rename-device", *PORT, "--name", "Switch"],
        ["rename-device", *TARGET, "--name", ""],
        ["rename-device", *TARGET, "--name", "A", "--name", "B"],
        ["rename-device", "--project-id", "P1", "--name", "Demo"],
        ["rename-device", "--device-id", "0012", "--name", "Demo"],
    ],
)
def test_invalid_change_never_accesses_credentials(
    argv: list[str], factory: MagicMock, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main([*argv, "--execute"]) == 2
    streams = capsys.readouterr()
    assert streams.out == ""
    error = json.loads(streams.err)
    assert error["ok"] is False
    assert error["error"]["type"] in {"UsageError", "ValueError"}
    factory.assert_not_called()


@pytest.mark.parametrize(
    "argv",
    [
        ["set-rate-limit", *PORT, "--ingress-mbps", "NaN"],
        ["set-port-comment", *PORT, "--comment="],
        ["set-poe", *PORT, "--state", "on", "--exec"],
        ["set-port-enabled", *PORT, "--state", "on", "--execute=false"],
        ["clear-rate-limit", *PORT, "--execute", "--execute"],
        ["rename-device", *TARGET, "--name", "Demo", "--exe"],
        ["repower", *PORT, "--execute", "--execute"],
    ],
)
def test_invalid_preview_or_execution_flag_fails_closed(
    argv: list[str], capsys: pytest.CaptureFixture[str], factory: MagicMock
) -> None:
    assert cli.main(argv) == 2
    output = capsys.readouterr()
    assert output.out == ""
    assert json.loads(output.err)["ok"] is False
    factory.assert_not_called()


def test_uncertain_write_is_not_retried(
    factory: MagicMock, capsys: pytest.CaptureFixture[str]
) -> None:
    apply = factory.return_value.__enter__.return_value.switch.return_value.apply
    apply.side_effect = WriteOutcomeUnknown("Verify the device before retrying")
    assert cli.main(["set-poe", *PORT, "--state", "off", "--execute"]) == 5
    streams = capsys.readouterr()
    assert streams.out == ""
    assert json.loads(streams.err)["error"]["type"] == "WriteOutcomeUnknown"
    factory.assert_called_once_with()
    apply.assert_called_once()
