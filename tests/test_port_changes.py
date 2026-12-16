"""Verify minimal, single-port writes against an in-memory switch."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from tplink_smbcloud import DeviceError, ProtocolError, SMBCloud, WriteOutcomeUnknown


def row(
    *,
    enabled: bool = True,
    poe: int = 3,
    ingress: str = "0",
    egress: str = "0",
    pvid: int = 7,
    lag: str = "0",
    blocked: bool = False,
) -> str:
    word = (enabled << 18) | (blocked << 16) | (poe << 14) | (3 << 11) | 1
    return f"1;{pvid};{lag};154;0;{ingress};{egress};{word}"


def reply(**device: object) -> httpx.Response:
    return httpx.Response(200, json={"error_code": 0, "result": {"responseData": device}})


class SwitchMock:
    def __init__(
        self,
        before: str,
        after: str | None = None,
        *,
        flags: int = 0,
        ack: httpx.Response | httpx.ReadTimeout | None = None,
    ) -> None:
        self.before = before
        self.after = after
        # pv uses a 17-bit word. Match the preflight enable and PoE bits.
        self.panel = ((int(before.split(";")[7]) >> 2) & 0x1F000) | (3 << 3) | flags
        self.ack = ack
        self.calls: list[str] = []
        self.patch: dict[str, str] | None = None

    def client(self) -> SMBCloud:
        return SMBCloud("u", "p", transport=httpx.MockTransport(self))

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        if request.url.path == "/tums/account/v1/login":
            assert not self.calls
            return httpx.Response(
                200, json={"error_code": 0}, headers={"Set-Cookie": "SESSIONID=fake; Path=/"}
            )
        assert request.url.path == "/tums/devConfig/v1/passthroughWithTimeout"
        body = json.loads(request.content)
        param = body.pop("param")
        assert body == {"projectId": "p", "devId": "d", "timeout": 10000}
        if param["method"] == "set":
            assert self.calls == ["pl", "pv"], "Missing preflight or repeated write"
            self.calls.append("set")
            self.patch = param["port"]["para"]
            assert param == {
                "method": "set",
                "port": {"table": "pl", "filter": [{"id": "1"}], "para": self.patch},
            }
            if isinstance(self.ack, httpx.ReadTimeout):
                raise self.ack
            return self.ack or reply(error_code=0)

        assert param["method"] == "get"
        table = param["port"]["table"]
        self.calls.append(table)
        value: str | None
        if table == "pv":
            value = f"1;1;0;{self.panel}"
        else:
            assert table == "pl"
            value = self.after if self.patch is not None else self.before
            assert value is not None, "Unexpected readback"
        return reply(error_code=0, port={"count": {table: 1}, table: [{f"{table}_1": value}]})


@pytest.mark.parametrize(
    ("method", "options", "before", "after", "patch"),
    [
        ("set_poe", {"enabled": False}, row(), row(poe=2), {"poe_state": "off"}),
        ("set_poe", {"enabled": True}, row(poe=2), row(), {"poe_state": "on"}),
        ("set_port_enabled", {"enabled": True}, row(enabled=False), row(), {"enable": "on"}),
        ("set_port_enabled", {"enabled": False}, row(), row(enabled=False), {"enable": "off"}),
        (
            "set_rate_limit",
            {"ingress_mbps": 10.125, "egress_mbps": 5},
            row(),
            row(ingress="278d", egress="1388"),
            {"ingress_bandwidth": "278d", "egress_bandwidth": "1388"},
        ),
        (
            "set_rate_limit",
            {"ingress_mbps": 0.001},
            row(egress="1388"),
            row(ingress="1", egress="1388"),
            {"ingress_bandwidth": "1"},
        ),
        (
            "set_rate_limit",
            {"egress_mbps": 1000},
            row(ingress="1"),
            row(ingress="1", egress="f4240"),
            {"egress_bandwidth": "f4240"},
        ),
        (
            "set_rate_limit",
            {"ingress_mbps": 1.001, "egress_mbps": 5},
            row(egress="1388"),
            row(ingress="3e9", egress="1388"),
            {"ingress_bandwidth": "3e9"},
        ),
        (
            "clear_rate_limit",
            {},
            row(ingress="278d", egress="1388"),
            row(),
            {"ingress_bandwidth": "0", "egress_bandwidth": "0"},
        ),
    ],
)
def test_only_requested_fields_are_sent_then_verified(
    method: str, options: dict[str, Any], before: str, after: str, patch: dict[str, str]
) -> None:
    mock = SwitchMock(before, after)
    with mock.client() as cloud:
        result = getattr(cloud.switch("p", "d"), method)(1, **options)
    assert mock.calls == ["pl", "pv", "set", "pl"]
    assert mock.patch == patch
    assert result.changed is True and result.verified is True
    assert result.action == method.replace("_", "-") and result.port_id == 1
    assert result.before != result.after


def test_idempotent_operations_only_read_configuration() -> None:
    mock = SwitchMock(row())
    with mock.client() as cloud:
        switch = cloud.switch("p", "d")
        assert switch.set_poe(1, True).changed is False
        assert switch.set_port_enabled(1, True).changed is False
        assert switch.clear_rate_limit(1).changed is False
    assert mock.calls == ["pl"] * 3


@pytest.mark.parametrize(
    ("before", "flags"),
    [(row(), 1), (row(), 1 << 10), (row(lag="2"), 0), (row(lag=""), 0)],
    ids=["uplink", "aggregate-panel", "aggregate-table", "missing-lag"],
)
def test_protected_ports_block_all_changes(before: str, flags: int) -> None:
    changes: list[tuple[str, dict[str, Any]]] = [
        ("set_poe", {"enabled": False}),
        ("set_port_enabled", {"enabled": False}),
        ("set_rate_limit", {"ingress_mbps": 1}),
    ]
    for method, args in changes:
        mock = SwitchMock(before, flags=flags)
        with mock.client() as cloud, pytest.raises(DeviceError):
            getattr(cloud.switch("p", "d"), method)(1, **args)
        assert mock.patch is None


def test_loop_blocked_port_cannot_be_enabled() -> None:
    mock = SwitchMock(row(enabled=False, blocked=True))
    with mock.client() as cloud, pytest.raises(DeviceError):
        cloud.switch("p", "d").set_port_enabled(1, True)
    assert mock.patch is None


def test_rate_must_fit_the_physical_port() -> None:
    mock = SwitchMock(row())
    with mock.client() as cloud, pytest.raises(DeviceError):
        cloud.switch("p", "d").set_rate_limit(1, ingress_mbps=1000.001)
    assert mock.patch is None


@pytest.mark.parametrize("poe", [0, 1], ids=["unsupported", "unknown"])
def test_poe_support_required(poe: int) -> None:
    mock = SwitchMock(row(poe=poe))
    with mock.client() as cloud, pytest.raises(DeviceError):
        cloud.switch("p", "d").set_poe(1, True)
    assert mock.patch is None


@pytest.mark.parametrize("ack", [httpx.ReadTimeout("lost"), reply(), reply(error_code=False)])
def test_ambiguous_write_never_replayed(ack: httpx.Response | httpx.ReadTimeout) -> None:
    mock = SwitchMock(row(), ack=ack)
    with mock.client() as cloud, pytest.raises(WriteOutcomeUnknown):
        cloud.switch("p", "d").set_poe(1, False)
    assert mock.calls == ["pl", "pv", "set"]


def test_explicit_rejection_never_falls_back_to_writing_entire_form() -> None:
    mock = SwitchMock(row(), ack=reply(error_code=-57634))
    with mock.client() as cloud, pytest.raises(DeviceError) as exc:
        cloud.switch("p", "d").set_rate_limit(1, ingress_mbps=5)
    assert exc.value.code == -57634
    assert mock.calls == ["pl", "pv", "set"]


@pytest.mark.parametrize(
    "after",
    [row(), row(poe=2, pvid=99), "truncated"],
    ids=["unchanged", "unexpected-pvid", "unreadable"],
)
def test_success_ack_requires_matching_readback(after: str) -> None:
    mock = SwitchMock(row(), after)
    with mock.client() as cloud, pytest.raises(WriteOutcomeUnknown):
        cloud.switch("p", "d").set_poe(1, False)
    assert mock.calls == ["pl", "pv", "set", "pl"]


@pytest.mark.parametrize("value", [0, 1])
def test_panel_must_confirm_poe_support(value: int) -> None:
    mock = SwitchMock(row())
    mock.panel = (mock.panel & ~(3 << 12)) | (value << 12)
    with mock.client() as cloud, pytest.raises(DeviceError):
        cloud.switch("p", "d").set_poe(1, False)
    assert mock.patch is None


def test_no_power_draw_does_not_mean_configured_off() -> None:
    mock = SwitchMock(row(), row(poe=2))
    mock.panel &= ~(1 << 12)
    with mock.client() as cloud:
        result = cloud.switch("p", "d").set_poe(1, False)
    assert result.before == {"poe_state": "on"}
    assert result.after == {"poe_state": "off"}


@pytest.mark.parametrize("flags", [1 << 14, 1 << 16])
def test_blocked_or_inconsistent_panel_prevents_enable(flags: int) -> None:
    mock = SwitchMock(row(enabled=False), flags=flags)
    with mock.client() as cloud, pytest.raises(DeviceError):
        cloud.switch("p", "d").set_port_enabled(1, True)
    assert mock.patch is None


@pytest.mark.parametrize(
    "extra",
    [
        {"success": False},
        {"devId": "other"},
        {"projectId": "other"},
        {"portId": "2"},
        {"portIdList": ["1", "2"]},
        {"portIdList": [True]},
    ],
)
def test_conflicting_receipt_cannot_confirm_change(extra: dict[str, Any]) -> None:
    mock = SwitchMock(row(), ack=reply(error_code=0, **extra))
    with mock.client() as cloud, pytest.raises(WriteOutcomeUnknown):
        cloud.switch("p", "d").set_poe(1, False)
    assert mock.calls == ["pl", "pv", "set"]


def test_unexpected_physical_port_type_change() -> None:
    mock = SwitchMock(row() + ";47;1;300;1", row(poe=2) + ";47;1;300;3")
    with mock.client() as cloud, pytest.raises(WriteOutcomeUnknown):
        cloud.switch("p", "d").set_poe(1, False)
    assert mock.calls.count("set") == 1


def test_switch_inner_target_checked_before_write() -> None:
    class WrongTarget(SwitchMock):
        def __call__(self, request: httpx.Request) -> httpx.Response:
            response = super().__call__(request)
            if self.calls == ["pl", "pv"]:
                return reply(**response.json()["result"]["responseData"], deviceIndex="other")
            return response

    mock = WrongTarget(row())
    with mock.client() as cloud, pytest.raises(ProtocolError):
        cloud.switch("p", "d").set_poe(1, False)
    assert mock.patch is None


def test_unknown_rate_and_missing_port_block_changes() -> None:
    mock = SwitchMock(row(ingress="-1"))
    with mock.client() as cloud:
        with pytest.raises(DeviceError):
            cloud.switch("p", "d").set_rate_limit(1, ingress_mbps=0)
        with pytest.raises(DeviceError):
            cloud.switch("p", "d").set_port_enabled(2, False)
    assert mock.calls == ["pl", "pl"]
