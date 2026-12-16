"""Exercise PoE recovery through a scripted in-memory cloud and switch."""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import quote

import httpx
import pytest

from tplink_smbcloud import (
    CloudError,
    DeviceError,
    PoeRecoveryContext,
    PoeRecoveryReason,
    PoeRecoveryResult,
    ProtocolError,
    RequestError,
    SMBCloud,
    WriteOutcomeUnknown,
)

_GET = {"method": "get", "port": {"table": "pl", "para": {"start": 3, "end": 4}}}
_PANEL = {"method": "get", "port": {"table": "pv"}}
_CYCLE = {"method": "do", "port": {"port_poe_reload": {"id": "4"}}}
_ENABLE = {
    "method": "set",
    "port": {"table": "pl", "filter": [{"id": "4"}], "para": {"poe_state": "on"}},
}


def _pl(poe: int, power: str, *, port: int = 4, lag: int = 0) -> dict[str, Any]:
    status = (1 << 18) | (2 << 16) | (poe << 14) | (3 << 11)
    value = quote(f"{port};7;{lag};154;{power};0;0;{status}")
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

    def __init__(
        self, *steps: tuple[dict[str, Any], dict[str, Any] | httpx.ReadTimeout | httpx.Response]
    ) -> None:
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
        if isinstance(reply, httpx.Response):
            return reply
        return httpx.Response(
            200, json={"error_code": 0, "result": {"responseData": {"error_code": 0, **reply}}}
        )


@pytest.mark.parametrize(
    ("power", "minimum", "watts"),
    [("50", 1, 5.0), ("10", 1, 1.0), ("0", 0, 0.0)],
    ids=["above-threshold", "at-threshold", "measured-zero-at-zero"],
)
def test_repower_at_or_above_threshold(power: str, minimum: float, watts: float) -> None:
    mock = _Console((_GET, _pl(3, power)), (_PANEL, _pv(3)), (_CYCLE, {}))
    with mock.client() as cloud:
        result = cloud.switch("p", "001").recover_poe(4, min_power_w=minimum)
    assert result == PoeRecoveryResult("p", "001", 4, "on", watts, "repower", True, False, None)
    assert not mock.steps


@pytest.mark.parametrize(
    ("poe", "power", "minimum", "state", "watts", "reason"),
    [
        (3, "9", 1, "on", 0.9, "below_threshold"),
        (3, "0", 1, "on", 0.0, "below_threshold"),
        (3, "24", 2.5, "on", 2.4, "below_threshold"),
        (3, "-1", 1, "on", None, "missing_power"),
        (2, "", 1, "off", None, "missing_power"),
        (0, "-1", 1, "unsupported", None, "unsupported"),
        (0, "0", 0, "unsupported", None, "unsupported"),
        (1, "-1", 1, "unknown", None, "unknown"),
        (1, "50", 1, "unknown", 5.0, "unknown"),
        (3, "-1", 0, "on", None, "missing_power"),
        (2, "", 0, "off", None, "missing_power"),
    ],
)
def test_skipped_after_one_read_preserves_state_and_reason(
    poe: int, power: str, minimum: float, state: str, watts: float | None, reason: PoeRecoveryReason
) -> None:
    mock = _Console((_GET, _pl(poe, power)))
    with mock.client() as cloud:
        result = cloud.switch("p", "001").recover_poe(4, min_power_w=minimum)
    assert result == PoeRecoveryResult("p", "001", 4, state, watts, "skipped", False, False, reason)
    assert not mock.steps


@pytest.mark.parametrize(("power", "watts"), [("0", 0.0), ("25", 2.5)])
def test_disabled_poe_is_enabled_once_and_verified_with_a_single_port_read(
    power: str, watts: float
) -> None:
    mock = _Console((_GET, _pl(2, power)), (_PANEL, _pv(2)), (_ENABLE, {}), (_GET, _pl(3, "45")))
    with mock.client() as cloud:
        result = cloud.switch("p", "001").recover_poe(4)
    assert result == PoeRecoveryResult("p", "001", 4, "off", watts, "enable", True, True, None)
    assert not mock.steps


def test_each_call_refreshes_the_port_at_the_default_threshold() -> None:
    mock = _Console((_GET, _pl(3, "10")), (_PANEL, _pv(3)), (_CYCLE, {}), (_GET, _pl(3, "9")))
    with mock.client() as cloud:
        switch = cloud.switch("p", "001")
        assert switch.recover_poe(4).action == "repower"
        assert switch.recover_poe(4).reason == "below_threshold"
    assert not mock.steps


@pytest.mark.parametrize("threshold", [-1, True, None, "0", float("nan"), float("inf")])
def test_invalid_threshold_is_rejected_before_login(threshold: Any) -> None:
    mock = _Console()
    with mock.client() as cloud, pytest.raises(ValueError):
        cloud.switch("p", "001").recover_poe(4, min_power_w=threshold)
    assert not mock.logged_in


def test_aggregation_membership_stops_before_panel_or_write() -> None:
    mock = _Console((_GET, _pl(3, "50", lag=1)))
    with mock.client() as cloud, pytest.raises(DeviceError):
        cloud.switch("p", "001").recover_poe(4)
    assert not mock.steps


def test_wrong_physical_port_cannot_drive_a_write() -> None:
    mock = _Console((_GET, _pl(3, "50", port=3)))
    with mock.client() as cloud, pytest.raises(ProtocolError):
        cloud.switch("p", "001").recover_poe(4)
    assert not mock.steps


@pytest.mark.parametrize(
    ("poe", "power", "flags"),
    [(3, "50", 1), (3, "50", 1 << 10), (2, "0", 1 << 10)],
    ids=["uplink", "aggregation-cycle", "aggregation-enable"],
)
def test_panel_protects_both_write_paths(poe: int, power: str, flags: int) -> None:
    mock = _Console((_GET, _pl(poe, power)), (_PANEL, _pv(poe, flags=flags)))
    with mock.client() as cloud, pytest.raises(DeviceError) as error:
        cloud.switch("p", "001").recover_poe(4)
    assert error.value.context is None
    assert not mock.steps


def test_targeted_read_requires_a_complete_panel_for_the_same_switch_size() -> None:
    panel = _pv(3)
    panel["port"]["pv"].pop()
    panel["port"]["count"]["pv"] = 7
    mock = _Console((_GET, _pl(3, "15")), (_PANEL, panel))
    with mock.client() as cloud, pytest.raises(ProtocolError):
        cloud.switch("p", "001").recover_poe(4)
    assert not mock.steps


@pytest.mark.parametrize(("poe", "power", "command"), [(3, "50", _CYCLE), (2, "0", _ENABLE)])
def test_no_retry_after_write_timeout(poe: int, power: str, command: dict[str, Any]) -> None:
    mock = _Console(
        (_GET, _pl(poe, power)), (_PANEL, _pv(poe)), (command, httpx.ReadTimeout("lost"))
    )
    with mock.client() as cloud, pytest.raises(WriteOutcomeUnknown) as error:
        cloud.switch("p", "001").recover_poe(4)
    assert error.value.context == {
        "action": "repower" if poe == 3 else "enable",
        "port_id": 4,
        "poe_state": "on" if poe == 3 else "off",
        "power_w": 5.0 if poe == 3 else 0.0,
    }
    assert not mock.steps


def test_enable_acknowledgement_alone_does_not_prove_recovery() -> None:
    mock = _Console((_GET, _pl(2, "0")), (_PANEL, _pv(2)), (_ENABLE, {}), (_GET, _pl(2, "0")))
    with mock.client() as cloud, pytest.raises(WriteOutcomeUnknown) as error:
        cloud.switch("p", "001").recover_poe(4)
    assert error.value.context == PoeRecoveryContext(
        action="enable", port_id=4, poe_state="off", power_w=0.0
    )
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


@pytest.mark.parametrize(
    ("response", "error_type"),
    [
        ({"error_code": -123}, CloudError),
        ({"error_code": 0, "result": {"responseData": {"error_code": -123}}}, DeviceError),
    ],
)
def test_rejection_retains_error_and_only_the_four_preflight_fields(
    response: dict[str, Any], error_type: type[CloudError] | type[DeviceError]
) -> None:
    rejection = httpx.Response(200, json={**response, "message": "private response"})
    mock = _Console((_GET, _pl(3, "48")), (_PANEL, _pv(3)), (_CYCLE, rejection))
    with mock.client() as cloud, pytest.raises(error_type) as error:
        cloud.switch("p", "001").recover_poe(4)
    assert error.value.code == -123
    assert "private response" not in str(error.value)
    assert error.value.context == {
        "action": "repower",
        "port_id": 4,
        "poe_state": "on",
        "power_w": 4.8,
    }
    assert not mock.steps


@pytest.mark.parametrize(
    "response",
    [
        _pl(1, "bad"),
        _pl(0, "bad"),
        {"port": {"count": {"pl": 8}, "pl": [{"invalid": ""}, {"pl_4": "4;1;0;154;0;0;0;0"}]}},
        _pl(0, "-1", port=3),
        {"port": {"count": {"pl": 8}, "pl": [{"pl_4": "truncated"}]}},
        {"port": {"count": {"pl": 8}, "pl": [{"pl_4": "4;1;0;154;0;0;0;0"}] * 2}},
    ],
)
def test_invalid_port_response_never_becomes_a_skip(response: dict[str, Any]) -> None:
    mock = _Console((_GET, response))
    with mock.client() as cloud, pytest.raises(ProtocolError) as error:
        cloud.switch("p", "001").recover_poe(4)
    assert error.value.context is None and not mock.steps


def test_unavailable_port_read_is_a_request_error() -> None:
    mock = _Console((_GET, httpx.Response(500)))
    with mock.client() as cloud, pytest.raises(RequestError) as error:
        cloud.switch("p", "001").recover_poe(4)
    assert error.value.context is None and not mock.steps


@pytest.mark.parametrize("poe", [0, 1])
def test_explicit_writes_remain_strict_when_recovery_would_skip(poe: int) -> None:
    mock = _Console((_GET, _pl(poe, "50")), (_GET, _pl(poe, "50")))
    with mock.client() as cloud:
        switch = cloud.switch("p", "001")
        with pytest.raises(DeviceError):
            switch.set_poe(4, True)
        with pytest.raises(DeviceError):
            switch.repower(4)
    assert not mock.steps


def test_unrecognized_decoder_state_does_not_silently_skip(monkeypatch: pytest.MonkeyPatch) -> None:
    # Only the explicitly defined "unknown" state is a structured skip.
    monkeypatch.setattr("tplink_smbcloud.ports._POE_STATES", ("unsupported", "new", "off", "on"))
    mock = _Console((_GET, _pl(1, "-1")))
    with mock.client() as cloud, pytest.raises(DeviceError) as error:
        cloud.switch("p", "001").recover_poe(4)
    assert error.value.context is None and not mock.steps
