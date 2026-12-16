"""Offline fixtures for the managed switch configuration tables."""

from __future__ import annotations

import json
from dataclasses import asdict
from typing import Any

import httpx
import pytest

from tplink_smbcloud import SMBCloud
from tplink_smbcloud import switch_config as cfg
from tplink_smbcloud.errors import ProtocolError


class Sender:
    def __init__(self, *pages: dict[str, Any]) -> None:
        self.pages = iter(pages)
        self.calls: list[tuple[dict[str, Any], bool]] = []

    def __call__(self, param: dict[str, Any], *, timed: bool = True) -> dict[str, Any]:
        assert param["method"] == "get"
        self.calls.append((param, timed))
        return next(self.pages)


def vlan_page(count: object, *rows: object) -> dict[str, Any]:
    return {"vlan": {"count": {"q": count}, "q": list(rows)}}


def test_public_switch_routes_and_uri_decoding() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/tums/account/v1/login":
            return httpx.Response(
                200, json={"error_code": 0}, headers={"Set-Cookie": "SESSIONID=fake; Path=/"}
            )
        body = json.loads(request.content)
        assert body["param"]["method"] == "get"
        if "vlan" in body["param"]:
            assert request.url.path == "/tums/devConfig/v1/passthroughWithTimeout"
            assert body["timeout"] == 10000
            page = vlan_page(1, {"q_12": "Lab%20A%3B12%3B0%3B5"})
        else:
            assert request.url.path == "/tums/devConfig/v1/passthrough"
            assert "timeout" not in body
            assert body["param"]["network"] == {"name": "loopback_global"}
            page = {"network": {"loopback_global": {"enable": "off"}}}
        result = {"responseData": json.dumps({"error_code": 0, **page})}
        return httpx.Response(200, json={"error_code": 0, "result": result})

    with SMBCloud("u", "p", transport=httpx.MockTransport(handler)) as cloud:
        switch = cloud.switch("demo-project", "demo-switch")
        assert switch.get_vlan(12) == cfg.VLAN(12, "Lab A", (1, 3), ())
        assert switch.get_loop_detection() == cfg.LoopDetection(False)


@pytest.mark.parametrize("mode", ["802.1q_vlan", "port_vlan", "mtu_vlan"])
def test_vlan_mode(mode: str) -> None:
    send = Sender({"vlan": {"vlan_mode": {"mode": mode}}})
    assert cfg.get_vlan_mode(send) == cfg.VLANMode(mode)
    assert send.calls == [({"method": "get", "vlan": {"name": "vlan_mode"}}, True)]


def test_vlan_membership_sparse_pages_and_large_bitmasks() -> None:
    first = {"q_1": "Default;1;5;2", "q_47": ""}
    second = {"q_1": "", "q_47": f"Lab;47;0;{(1 << 55) + 1}"}
    send = Sender(vlan_page("2", first), vlan_page(2, second))
    assert cfg.get_vlans(send) == [
        cfg.VLAN(1, "Default", (2,), (1, 3)),
        cfg.VLAN(47, "Lab", (1, 56), ()),
    ]
    assert send.calls == [
        ({"method": "get", "vlan": {"table": "q", "para": {"start": 0, "end": 10}}}, True),
        ({"method": "get", "vlan": {"table": "q", "para": {"start": 1, "end": 11}}}, True),
    ]


@pytest.mark.parametrize(
    "row",
    [
        None,
        {},
        {"q_1": 123},
        {"q_1": "missing-fields"},
        {"q_1": "Default;2;1;2"},
        {"q_1": "Default;1;3;2"},
        {"q_0": "Invalid;0;0;0"},
        {"q_4095": "Invalid;4095;0;0"},
        {"q_1": "Default;1;-1;0"},
        {"q_1": "Default;1;0;0;trailing"},
        {"q_1": "Default;1;0;0.1"},
        {"q_1": "Default;1;0;" + "9" * 5000},
        {"other_1": "Default;1;0;0"},
    ],
)
def test_bad_vlan_row(row: object) -> None:
    with pytest.raises(ProtocolError):
        cfg.get_vlans(Sender(vlan_page(1, row)))


def test_empty_table() -> None:
    assert cfg.get_vlans(Sender(vlan_page(0))) == []


@pytest.mark.parametrize(
    "pages",
    [
        [{}],
        [{"vlan": {"q": []}}],
        [{"vlan": {"q": {}, "count": {"q": 0}}}],
        [vlan_page(False)],
        [vlan_page(1)],
        [vlan_page(0, {"q_1": "Default;1;0;0"})],
        [vlan_page(2, {"q_1": "Default;1;0;0"}), vlan_page(2, {"q_2": ""})],
        [vlan_page(2, {"q_1": "Default;1;0;0"}), vlan_page(2, {"q_1": "Default;1;0;0"})],
        [vlan_page(2, {"q_1": "Default;1;0;0"}), vlan_page(3, {"q_2": "New;2;0;0"})],
    ],
)
def test_invalid_or_incomplete_pagination(pages: list[dict[str, Any]]) -> None:
    with pytest.raises(ProtocolError):
        cfg.get_vlans(Sender(*pages))


def test_lag_table_uses_ordinary_passthrough_and_capacity_uses_timeout() -> None:
    send = Sender(
        {"lag": {"lag": [{"lag_2": "2;0"}], "count": {"lag": 2}}},
        {"lag": {"lag": [{"lag_1": "1;9"}], "count": {"lag": 2}}},
        {"lag": {"lag_ability": {"max_lag_num": "4"}}},
    )
    assert cfg.get_lags(send) == [cfg.LAG(1, (1, 4)), cfg.LAG(2, ())]
    assert cfg.get_lag_capacity(send) == cfg.LAGCapacity(4)
    assert send.calls == [
        ({"method": "get", "lag": {"table": "lag", "para": {"start": 0, "end": 10}}}, False),
        ({"method": "get", "lag": {"table": "lag", "para": {"start": 1, "end": 11}}}, False),
        ({"method": "get", "lag": {"name": "lag_ability"}}, True),
    ]


@pytest.mark.parametrize("row", ["1", "1;-1", "1;4;2", "2;4"])
def test_invalid_lag_row(row: str) -> None:
    send = Sender({"lag": {"lag": [{"lag_1": row}], "count": {"lag": 1}}})
    with pytest.raises(ProtocolError):
        cfg.get_lags(send)


def dhcp_sender(**settings: Any) -> Sender:
    return Sender(
        {"network": {"dhcp_snooping_global": {"enable": "off"}}},
        {"network": {"dhcp_snooping": settings}},
    )


def test_dhcp_trust_is_independent_of_global_state() -> None:
    send = dhcp_sender(
        port_enable="5, 1-3",
        port_disable="4,6",
        lag_enable="1",
        lag_disable="2-4",
    )
    assert cfg.get_dhcp_snooping(send) == cfg.DHCPSnooping(
        False, (1, 2, 3, 5), (4, 6), (1,), (2, 3, 4)
    )
    assert send.calls == [
        ({"method": "get", "network": {"name": "dhcp_snooping_global"}}, False),
        ({"method": "get", "network": {"name": "dhcp_snooping"}}, False),
    ]


def test_empty_dhcp_trust_lists() -> None:
    send = dhcp_sender(port_enable="", port_disable="1-3")
    assert cfg.get_dhcp_snooping(send) == cfg.DHCPSnooping(False, (), (1, 2, 3), (), ())


@pytest.mark.parametrize(
    "selection", ["-1", "0", "4-1", "x", "1,,2", "1-2-3", "2,2", "3", "1-999999999", False]
)
def test_invalid_or_overlapping_trust_lists(selection: object) -> None:
    with pytest.raises(ProtocolError):
        cfg.get_dhcp_snooping(dhcp_sender(port_enable=selection, port_disable="3"))


def test_loop_detection() -> None:
    send = Sender({"network": {"loopback_global": {"enable": "on"}}})
    assert cfg.get_loop_detection(send) == cfg.LoopDetection(True)
    assert send.calls == [({"method": "get", "network": {"name": "loopback_global"}}, False)]


def test_invalid_settings_are_never_interpreted_as_disabled() -> None:
    with pytest.raises(ProtocolError):
        cfg.get_loop_detection(Sender({"network": {"loopback_global": {"enable": None}}}))
    with pytest.raises(ProtocolError):
        cfg.get_dhcp_snooping(Sender({"network": {}}))
    with pytest.raises(ProtocolError):
        cfg.get_vlan_mode(Sender({"vlan": {"vlan_mode": {"mode": ""}}}))
    with pytest.raises(ProtocolError):
        cfg.get_lag_capacity(Sender({"lag": {"lag_ability": {"max_lag_num": True}}}))


def test_management_interface_returns_only_selected_fields() -> None:
    settings = {
        "state": "static",
        "ip_address": "192.0.2.44",
        "subnet_mask": "255.255.255.0",
        "default_gateway": "192.0.2.1",
        "manager_vlan": "135",
        "password": "discard-me",
        "extra": "discard-me",
    }
    send = Sender({"network": {"if_info": settings}})
    (interface,) = cfg.get_interfaces(send)
    assert asdict(interface) == {
        "state": "static",
        "ip_address": "192.0.2.44",
        "subnet_mask": "255.255.255.0",
        "default_gateway": "192.0.2.1",
        "manager_vlan": 135,
    }
    assert send.calls == [({"method": "get", "network": {"name": "if_info"}}, False)]


def test_pending_dhcp_has_no_assigned_address() -> None:
    send = Sender({"network": {"if_info": {"state": "dhcp", "ip_address": ""}}})
    assert cfg.get_interfaces(send) == [cfg.NetworkInterface("dhcp", None, None, None, None)]


@pytest.mark.parametrize(
    "fields",
    [
        {"state": None},
        {"ip_address": "discard-me"},
        {"subnet_mask": "255.0.255.0"},
        {"subnet_mask": "0.0.0.255"},
        {"manager_vlan": "4095"},
        {"default_gateway": 1},
    ],
)
def test_invalid_management_fields_are_not_echoed(fields: dict[str, object]) -> None:
    send = Sender({"network": {"if_info": {"state": "dhcp", **fields}}})
    with pytest.raises(ProtocolError) as info:
        cfg.get_interfaces(send)
    assert "discard-me" not in str(info.value)
