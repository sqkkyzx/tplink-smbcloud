"""Synthetic table snapshots for traffic, PoE and history. No live requests."""

import json
from dataclasses import replace
from typing import Any

import httpx
import pytest

from tplink_smbcloud import SMBCloud
from tplink_smbcloud.errors import ProtocolError
from tplink_smbcloud.ports import Port
from tplink_smbcloud.telemetry import (
    PoeSummary,
    PortHistory,
    SpeedPoint,
    enrich_ports,
    parse_history,
    summarize_poe,
)

FIRST = Port(1, True, "up", "on", 3.2, 15.4, "100M")
SECOND = Port(2, True, "down", "off", None, 15.4, None)


def snapshot(table: str, *rows: tuple[int, str]) -> dict[str, Any]:
    entries = [{f"{table}_{i}": value} for i, value in rows]
    return {"port": {"count": {table: len(rows)}, table: entries}}


def test_join_uses_physical_ids_and_preserves_original_snapshots() -> None:
    # Panel flags are packed separately from the port configuration.
    flags = (3 << 12) | (1 << 11) | 1
    overview = snapshot("pv", (2, "2;0"), (1, f"1;1;0;{flags};0"))
    rates = snapshot("ps", (1, "1,0,f4240"), (2, "2,,A"))
    comments = [
        {"portId": "2", "portComment": "", "connectedDeviceType": None},
        {
            "portId": 1,
            "portComment": "Lab, 100% ready",
            "connectedDeviceType": {"connectedDeviceName": "Camera"},
        },
    ]
    first, second = enrich_ports(
        [FIRST, SECOND], overview=overview, traffic=rates, comments=comments
    )
    assert first == replace(
        FIRST,
        is_uplink=True,
        poe_abnormal=True,
        up_mbps=0.0,
        down_mbps=1000.0,
        comment="Lab, 100% ready",
        connected_device_type="Camera",
    )
    assert second == replace(SECOND, is_uplink=False, down_mbps=0.01, comment="")
    assert FIRST.comment is None and SECOND.is_uplink is None
    assert enrich_ports([first, second]) == [first, second]


def test_healthy_poe_is_distinct_from_missing_or_disabled() -> None:
    (port,) = enrich_ports([FIRST], overview=snapshot("pv", (1, "1;0;12288")))
    assert port.poe_abnormal is False and FIRST.poe_abnormal is None
    assert port.up_mbps is None and port.comment is None


@pytest.mark.parametrize(
    "extra",
    [
        {"overview": {}},
        {"overview": {"port": {"count": {"pv": True}, "pv": []}}},
        {"overview": snapshot("pv", (1, "1"))},
        {"overview": snapshot("pv", (1, "1;131072"))},
        {"overview": snapshot("pv", (2, "1;0"))},
        {"traffic": snapshot("ps")},
        {"traffic": snapshot("ps", (1, "2,1,1"))},
        {"traffic": snapshot("ps", (1, "1,xyz,4"))},
        {"traffic": snapshot("ps", (1, "1,4"))},
        {"traffic": snapshot("ps", (1, ""))},
        {"traffic": {"port": {"count": {"ps": 1}, "ps": [{"pv_1": "1,0,1"}]}}},
        {"traffic": {"port": {"count": {"ps": 1}, "ps": []}}},
        {"comments": {}},
        {"comments": []},
        {"comments": [{"portId": False}]},
        {"comments": [{"portId": 9}]},
        {"comments": [{"portId": 1, "portComment": []}]},
        {"comments": [{"portId": 1, "connectedDeviceType": 3}]},
        {"comments": [{"portId": 1, "connectedDeviceType": {"connectedDeviceName": 3}}]},
    ],
)
def test_rejects_unusable_or_foreign_telemetry(extra: dict[str, Any]) -> None:
    with pytest.raises(ProtocolError):
        enrich_ports([FIRST], **extra)


def test_duplicate_ids_are_not_silently_overwritten() -> None:
    with pytest.raises(ProtocolError):
        enrich_ports([FIRST, FIRST])
    with pytest.raises(ProtocolError):
        enrich_ports([FIRST, SECOND], traffic=snapshot("ps", (1, "1,1,0"), (1, "1,0,1")))
    with pytest.raises(ProtocolError):
        enrich_ports([FIRST, SECOND], comments=[{"portId": 1}, {"portId": "1"}])
    with pytest.raises(ProtocolError):
        summarize_poe([FIRST, FIRST])


@pytest.mark.parametrize("mode", ["hour", "halfday", "day", "week"])
def test_history_in_unix_seconds_and_kilobytes_per_second(mode: str) -> None:
    data = {
        "endTs": 1700000060,
        "sequences": [
            {"ts": "1700000000", "upSpeed": 0, "downSpeed": 23.5},
            {"ts": "1700000060", "upSpeed": 11, "downSpeed": None},
        ],
    }
    assert parse_history(data, 3, mode) == PortHistory(
        3,
        mode,
        1700000060,
        (SpeedPoint(1700000000, 0.0, 23.5), SpeedPoint(1700000060, 11.0, None)),
    )
    assert parse_history({"endTs": 1700000060, "sequences": []}, 3, mode).points == ()


@pytest.mark.parametrize(
    "data",
    [
        {},
        {"endTs": False, "sequences": []},
        {"endTs": 1700000060000, "sequences": []},
        {"endTs": 3, "sequences": None},
        {"endTs": 3, "sequences": [{"ts": 1}]},
        {"endTs": 3, "sequences": [{"ts": 1, "upSpeed": False, "downSpeed": 0}]},
        {"endTs": 3, "sequences": [{"ts": 1, "upSpeed": float("inf"), "downSpeed": 0}]},
        {"endTs": 3, "sequences": [{"ts": 1, "upSpeed": 3, "downSpeed": -1}]},
        {"endTs": 3, "sequences": [{"ts": 4, "upSpeed": 1, "downSpeed": 0}]},
        {"endTs": 3, "sequences": [{"ts": 2, "upSpeed": 1, "downSpeed": 0}] * 2},
    ],
)
def test_history_rejects_unreliable_points(data: object) -> None:
    with pytest.raises(ProtocolError):
        parse_history(data, 1, "day")


def test_history_rejects_unknown_mode_or_invalid_port() -> None:
    with pytest.raises(ValueError):
        parse_history({}, 1, "month")
    with pytest.raises(ValueError):
        parse_history({}, True, "hour")


def test_poe_summary_counts_enabled_and_actually_powered_ports_separately() -> None:
    idle = replace(FIRST, port_id=3, power_w=0.0)
    no_poe = replace(SECOND, port_id=4, poe_state="unsupported")
    unknown = replace(SECOND, port_id=5, poe_state="unknown")
    ports = [unknown, no_poe, idle, FIRST, SECOND]
    assert summarize_poe(ports) == PoeSummary(5, 3, 2, 1, 2, (2, 5), (5,), 3.2, False)
    assert summarize_poe([FIRST, idle, no_poe]) == PoeSummary(3, 2, 2, 1, 2, (), (), 3.2, True)


def test_missing_power_is_never_reported_as_zero() -> None:
    assert summarize_poe([SECOND]).total_power_w is None
    assert summarize_poe([replace(SECOND, power_w=0.0)]).total_power_w == 0.0
    assert summarize_poe([FIRST, replace(FIRST, port_id=3, power_w=0.1)]).total_power_w == 3.3


class MockTelemetry:
    """Require the expected HTTP routes, IDs and one login per client."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        path = request.url.path
        if path == "/tums/account/v1/login":
            assert not self.calls
            self.calls.append("login")
            return httpx.Response(
                200, json={"error_code": 0}, headers={"Set-Cookie": "SESSIONID=demo; Path=/"}
            )
        assert "SESSIONID=demo" in request.headers["cookie"]
        body = json.loads(request.content)
        result: object
        if path == "/tums/devConfig/v1/passthroughWithTimeout":
            table = body["param"]["port"]["table"]
            self.calls.append(table)
            params = {
                "pl": {"table": "pl", "para": {"start": 0, "end": 10}},
                "pv": {"table": "pv"},
                "ps": {"table": "ps", "para": {"start": 0, "end": 2}},
            }
            if table == "pl" and body["param"]["port"]["para"]["end"] == 1:
                params["pl"] = {"table": "pl", "para": {"start": 0, "end": 1}}
            assert body == {
                "devId": "d",
                "projectId": "p",
                "timeout": 10000,
                "param": {"method": "get", "port": params[table]},
            }
            tables = {
                "pl": snapshot(
                    "pl",
                    (2, "2;4;0;154;0;0;0;294912"),
                    (1, "1;4;0;154;32;0;0;442368"),
                ),
                "pv": snapshot("pv", (2, "2;0"), (1, "1;0;12289")),
                "ps": snapshot("ps", (1, "1%2C3e8%2C0"), (2, "2,0,0")),
            }
            result = {"responseData": {"error_code": 0, **tables[table]}}
        elif path == "/tums/devConfig/v2/getPortInfoList":
            self.calls.append("comments")
            assert body == {"projectId": "p", "deviceIndex": "d", "portIdList": ["1", "2"]}
            result = [{"portId": "2", "portComment": ""}, {"portId": "1", "portComment": "AP"}]
        else:
            assert path == "/tums/stats/v1/getDeviceInterfaceSpeedSequence"
            self.calls.append("history")
            assert body == {"projectId": "p", "devId": "d", "ifName": "2", "mode": "halfday"}
            result = {
                "endTs": 1700000060,
                "sequences": [{"ts": "1700000000", "upSpeed": 0, "downSpeed": 1}],
            }
        return httpx.Response(200, json={"error_code": 0, "result": result})


@pytest.mark.parametrize(
    ("options", "extra"),
    [
        ({}, []),
        ({"overview": True}, ["pv"]),
        ({"traffic": True}, ["ps"]),
        ({"comments": True}, ["comments"]),
        ({"traffic": True, "comments": True}, ["ps", "comments"]),
        ({"detailed": True}, ["pv", "ps", "comments"]),
        ({"detailed": True, "traffic": True}, ["pv", "ps", "comments"]),
    ],
)
def test_client_only_requests_selected_tables(options: dict[str, bool], extra: list[str]) -> None:
    handler = MockTelemetry()
    with SMBCloud("u", "p", transport=httpx.MockTransport(handler)) as cloud:
        first, second = cloud.switch("p", "d").get_ports(**options)
    assert handler.calls == ["login", "pl", *extra]
    assert (first.port_id, second.port_id) == (1, 2)
    assert first.is_uplink is (True if "pv" in extra else None)
    assert first.up_mbps == (1.0 if "ps" in extra else None)
    assert first.comment == ("AP" if "comments" in extra else None)


def test_client_single_port_reads_and_summary_do_not_enable_optional_calls() -> None:
    handler = MockTelemetry()
    with SMBCloud("u", "p", transport=httpx.MockTransport(handler)) as cloud:
        switch = cloud.switch("p", "d")
        assert switch.get_poe_status(1).comment is None
        summary = switch.get_poe_summary()
        assert summary == PoeSummary(2, 2, 1, 1, 2, (), (), 3.2, True)
        assert handler.calls == ["login", "pl", "pl"]
        port = switch.get_poe_status(1, detailed=True)
        assert (port.comment, port.up_mbps, port.is_uplink) == ("AP", 1.0, True)
        assert handler.calls == ["login", "pl", "pl", "pl", "pv", "ps", "comments"]


def test_client_history_validates_locally_then_reads_only_the_history_route() -> None:
    handler = MockTelemetry()
    with SMBCloud("u", "p", transport=httpx.MockTransport(handler)) as cloud:
        switch = cloud.switch("p", "d")
        with pytest.raises(ValueError):
            switch.get_port_history(0)
        with pytest.raises(ValueError):
            switch.get_port_history(2, "month")
        assert not handler.calls
        history = switch.get_port_history(2, "halfday")
        assert history == PortHistory(2, "halfday", 1700000060, (SpeedPoint(1700000000, 0, 1),))
        assert handler.calls == ["login", "history"]
