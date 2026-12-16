"""Exercise PoE recovery through a scripted in-memory cloud and switch."""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import quote

import httpx
import pytest

from tplink_smbcloud import DeviceError, ProtocolError, SMBCloud, WriteOutcomeUnknown

_GET = {"method": "get", "port": {"table": "pl", "para": {"start": 3, "end": 4}}}
_PANEL = {"method": "get", "port": {"table": "pv"}}
_CYCLE = {"method": "do", "port": {"port_poe_reload": {"id": "4"}}}
_ENABLE = {
    "method": "set",
    "port": {"table": "pl", "filter": [{"id": "4"}], "para": {"poe_state": "on"}},
}


def _pl(poe: int, power: str, *, port: int = 4) -> dict[str, Any]:
    status = (1 << 18) | (2 << 16) | (poe << 14) | (3 << 11)
    value = quote(f"{port};7;0;154;{power};0;0;{status}")
    # One populated slot in an eight-port table. The request is for physical port 4.
    rows = [{f"pl_{i}": value if i == port else ""} for i in range(1, 9)]
    return {"port": {"count": {"pl": 8}, "pl": rows}}


def _pv(poe: int, *, flags: int = 0) -> dict[str, Any]:
    word = (1 << 16) | (poe << 12)
    # Another port is an uplink. Only the selected port's flags affect this decision.
    rows = [{f"pv_{i}": f"{i};1;0;{word | (flags if i == 4 else 1)}"} for i in range(1, 9)]
    return {"port": {"count": {"pv": 8}, "pv": rows}}


class _Console:
    """Enforce exact operation order, target, payload and request count."""

    def __init__(self, *steps: tuple[dict[str, Any], dict[str, Any] | httpx.ReadTimeout]) -> None:
        self.steps = list(steps)
        self.logged_in = False

    def client(self) -> SMBCloud:
        return SMBCloud("test", "test", transport=httpx.MockTransport(self))

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        if request.url.path == "/tums/account/v1/login":
            assert not self.logged_in and self.steps, "Unexpected login"
            self.logged_in = True
            return httpx.Response(
                200, headers={"Set-Cookie": "SESSIONID=test; Path=/"}, json={"error_code": 0}
            )
        assert self.logged_in and self.steps, "Unexpected read or repeated write"
        assert request.url.path == "/tums/devConfig/v1/passthroughWithTimeout"
        param, reply = self.steps.pop(0)
        assert json.loads(request.content) == {
            "projectId": "p",
            "devId": "001",
            "param": param,
            "timeout": 10000,
        }
        if isinstance(reply, httpx.ReadTimeout):
            raise reply
        return httpx.Response(
            200, json={"error_code": 0, "result": {"responseData": {"error_code": 0, **reply}}}
        )


def test_threshold_is_inclusive_and_each_call_refreshes_the_port() -> None:
    mock = _Console(
        (_GET, _pl(3, "10")),
        (_PANEL, _pv(3)),
        (_CYCLE, {}),
        (_GET, _pl(3, "9")),
    )
    with mock.client() as cloud:
        switch = cloud.switch("p", "001")
        result = switch.recover_poe(4)
        assert (result.project_id, result.device_id, result.port_id) == ("p", "001", 4)
        assert (result.poe_state, result.power_w, result.action) == ("on", 1.0, "repower")
        assert result.accepted and not result.verified and result.reason is None
        skipped = switch.recover_poe(4)
        assert (skipped.action, skipped.reason, skipped.power_w) == (
            "skipped",
            "below_threshold",
            0.9,
        )
        assert not skipped.accepted and not skipped.verified
    assert not mock.steps


def test_zero_threshold_includes_measured_zero() -> None:
    mock = _Console((_GET, _pl(3, "0")), (_PANEL, _pv(3)), (_CYCLE, {}))
    with mock.client() as cloud:
        result = cloud.switch("p", "001").recover_poe(4, min_power_w=0)
    assert result.action == "repower" and result.power_w == 0
    assert not mock.steps


def test_custom_threshold_does_not_round_up_measured_power() -> None:
    mock = _Console((_GET, _pl(3, "24")))
    with mock.client() as cloud:
        result = cloud.switch("p", "001").recover_poe(4, min_power_w=2.5)
    assert result.reason == "below_threshold" and result.power_w == 2.4
    assert not mock.steps


@pytest.mark.parametrize("power", ["0", "25"])
def test_disabled_poe_is_enabled_once_and_verified_with_a_single_port_read(power: str) -> None:
    mock = _Console((_GET, _pl(2, power)), (_PANEL, _pv(2)), (_ENABLE, {}), (_GET, _pl(3, "45")))
    with mock.client() as cloud:
        result = cloud.switch("p", "001").recover_poe(4)
    assert (result.action, result.poe_state, result.power_w) == ("enable", "off", int(power) / 10)
    assert result.accepted and result.verified and result.reason is None
    assert not mock.steps


@pytest.mark.parametrize(("poe", "power"), [(3, "-1"), (2, "")])
def test_missing_power_is_not_zero_even_with_no_threshold(poe: int, power: str) -> None:
    mock = _Console((_GET, _pl(poe, power)))
    with mock.client() as cloud:
        result = cloud.switch("p", "001").recover_poe(4, min_power_w=0)
    assert (result.action, result.reason, result.power_w) == ("skipped", "missing_power", None)
    assert not result.accepted and not result.verified and not mock.steps


@pytest.mark.parametrize("threshold", [-1, True, None, "0", float("nan"), float("inf")])
def test_invalid_threshold_is_rejected_before_login(threshold: Any) -> None:
    mock = _Console()
    with mock.client() as cloud, pytest.raises(ValueError):
        cloud.switch("p", "001").recover_poe(4, min_power_w=threshold)
    assert not mock.logged_in


@pytest.mark.parametrize("poe", [0, 1])
def test_unknown_or_unsupported_poe_cannot_be_recovered(poe: int) -> None:
    mock = _Console((_GET, _pl(poe, "-1")))
    with mock.client() as cloud, pytest.raises(DeviceError):
        cloud.switch("p", "001").recover_poe(4)
    assert not mock.steps


def test_wrong_physical_port_cannot_drive_a_write() -> None:
    mock = _Console((_GET, _pl(3, "50", port=3)))
    with mock.client() as cloud, pytest.raises(ProtocolError):
        cloud.switch("p", "001").recover_poe(4)
    assert not mock.steps


@pytest.mark.parametrize(("poe", "flags"), [(3, 1), (2, 1 << 10)], ids=["uplink", "aggregation"])
def test_panel_protects_both_write_paths(poe: int, flags: int) -> None:
    mock = _Console((_GET, _pl(poe, "15")), (_PANEL, _pv(poe, flags=flags)))
    with mock.client() as cloud, pytest.raises(DeviceError):
        cloud.switch("p", "001").recover_poe(4)
    assert not mock.steps


def test_targeted_read_requires_a_complete_panel_for_the_same_switch_size() -> None:
    panel = _pv(3)
    panel["port"]["pv"].pop()
    panel["port"]["count"]["pv"] = 7
    mock = _Console((_GET, _pl(3, "15")), (_PANEL, panel))
    with mock.client() as cloud, pytest.raises(ProtocolError):
        cloud.switch("p", "001").recover_poe(4)
    assert not mock.steps


@pytest.mark.parametrize(("poe", "command"), [(3, _CYCLE), (2, _ENABLE)])
def test_no_retry_after_write_timeout(poe: int, command: dict[str, Any]) -> None:
    mock = _Console(
        (_GET, _pl(poe, "15")), (_PANEL, _pv(poe)), (command, httpx.ReadTimeout("lost"))
    )
    with mock.client() as cloud, pytest.raises(WriteOutcomeUnknown):
        cloud.switch("p", "001").recover_poe(4)
    assert not mock.steps


def test_enable_acknowledgement_alone_does_not_prove_recovery() -> None:
    mock = _Console((_GET, _pl(2, "0")), (_PANEL, _pv(2)), (_ENABLE, {}), (_GET, _pl(2, "0")))
    with mock.client() as cloud, pytest.raises(WriteOutcomeUnknown):
        cloud.switch("p", "001").recover_poe(4)
    assert not mock.steps


def test_count_drift_during_enable_invalidates_readback() -> None:
    changed = _pl(3, "15")
    changed["port"]["count"]["pl"] = 12
    mock = _Console((_GET, _pl(2, "0")), (_PANEL, _pv(2)), (_ENABLE, {}), (_GET, changed))
    with mock.client() as cloud, pytest.raises(WriteOutcomeUnknown):
        cloud.switch("p", "001").recover_poe(4)
    assert not mock.steps


@pytest.mark.parametrize("port_id", [True, 0, -1, 65536, "4", [4]])
def test_invalid_recovery_port_never_logs_in(port_id: Any) -> None:
    mock = _Console()
    with mock.client() as cloud, pytest.raises(ValueError):
        cloud.switch("p", "001").recover_poe(port_id)
    assert not mock.logged_in


def test_query_then_repower_cannot_reuse_an_old_power_reading() -> None:
    mock = _Console((_GET, _pl(3, "80")), (_GET, _pl(3, "0")))
    with mock.client() as cloud:
        switch = cloud.switch("p", "001")
        assert switch.get_poe_status(4).power_w == 8
        with pytest.raises(DeviceError):
            switch.repower(4, min_power_w=1)
    assert not mock.steps
