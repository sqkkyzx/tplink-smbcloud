"""Synthetic responses for the web dashboard. No PyPI or SMBCloud credentials."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from tplink_smbcloud import ProtocolError, SMBCloud


def session(*pages: object) -> tuple[SMBCloud, list[tuple[str, dict[str, Any]]]]:
    calls: list[tuple[str, dict[str, Any]]] = []
    responses = iter(pages)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/tums/account/v1/login":
            return httpx.Response(
                200, json={"error_code": 0}, headers={"Set-Cookie": "SESSIONID=fake; Path=/"}
            )
        assert request.url.path.startswith("/tums/stats/v2/")
        calls.append((request.url.path.rsplit("/", 1)[1], json.loads(request.content)))
        return httpx.Response(200, json={"error_code": 0, "result": next(responses)})

    return SMBCloud("u", "p", transport=httpx.MockTransport(handler)), calls


def test_switches_scope_pagination_and_nullable_power() -> None:
    first = {"deviceIndex": "001", "deviceName": "Office", "status": 0, "power": None}
    second = {"devId": 5, "deviceName": "Room", "status": 2, "power": "0", "private": "ignored"}
    cloud, calls = session({"total": 2, "list": [first]}, {"total": 2, "list": [second]})
    with cloud:
        left, right = cloud.get_poe_switches("P")
    assert left["device_id"] == "001" and left["online"] is False
    assert left["power_w"] is None
    assert right["device_id"] == "5" and right["online"] is None
    assert right["power_w"] == 0 and "private" not in right
    assert calls == [
        (
            "getPoeSwitchList",
            {"filterAnd": {"projectId": "P", "groupId": "-1"}, "start": i, "limit": 50},
        )
        for i in (0, 1)
    ]


def test_empty_switch_inventory_and_mac_only_identity() -> None:
    cloud, _ = session(
        {"total": 0, "list": []}, {"total": 1, "list": [{"mac": "demo", "power": 1.5}]}
    )
    with cloud:
        assert cloud.get_poe_switches("p") == []
        (device,) = cloud.get_poe_switches("p")
        assert device["device_id"] is None and device["power_w"] == 1.5


@pytest.mark.parametrize(
    "row",
    [
        {"deviceIndex": True},
        {"deviceIndex": []},
        {"deviceIndex": "D", "projectId": "q"},
        {"deviceIndex": "D", "power": -1},
        {"mac": [], "power": 1},
        {"ip": "example"},
        {"devId": "D", "power": "nan"},
        {"devId": "D", "status": True},
        {"devId": "D", "power": False},
    ],
)
def test_malformed_switch(row: object) -> None:
    cloud, _ = session({"total": 1, "list": [row]})
    with cloud, pytest.raises(ProtocolError):
        cloud.get_poe_switches("p")


@pytest.mark.parametrize(
    "bad",
    [
        {"total": 1, "list": []},
        {"total": 2, "list": []},
        {"total": 2, "list": [{"deviceIndex": "D"}]},
        {"total": 2, "list": None},
    ],
)
def test_inconsistent_pages(bad: object) -> None:
    cloud, _ = session({"total": 2, "list": [{"deviceIndex": "D"}]}, bad)
    with cloud, pytest.raises(ProtocolError):
        cloud.get_poe_switches("p")


def test_group_totals_and_histories_preserve_nulls_and_order() -> None:
    cloud, calls = session(
        {"onlineCount": 3, "offlineCount": 2},
        {"endTs": 123, "list": [{"ts": 123, "power": 9.1}, {"ts": "122", "power": None}]},
        {"endTs": 123, "list": [{"ts": 123, "normalPowerCount": 2, "highPowerCount": 0}]},
        {"list": []},
    )
    with cloud:
        assert cloud.get_poe_switch_count("P", "G") == {"online_count": 3, "offline_count": 2}
        assert cloud.get_poe_power_history("P", group_id="G") == {
            "mode": "day",
            "end_ts": 123,
            "points": [{"ts": 122, "power_w": None}, {"ts": 123, "power_w": 9.1}],
        }
        assert cloud.get_poe_count_history("P", "week", group_id="G")["points"] == [
            {"ts": 123, "normal_count": 2, "high_count": 0}
        ]
        assert cloud.get_poe_power_history("P", "halfday")["points"] == []
    scope = {"projectId": "P", "groupId": "G"}
    assert calls == [
        ("getPoeSwitchCount", scope),
        ("getAllPoePowerHistory", {**scope, "mode": "day"}),
        ("getPoeCountHistory", {**scope, "mode": "week"}),
        ("getAllPoePowerHistory", {"projectId": "P", "groupId": "-1", "mode": "halfday"}),
    ]


@pytest.mark.parametrize(
    "row",
    [
        {"ts": True, "power": 1},
        {"ts": 1, "power": "-2"},
        {"ts": 1, "power": "inf"},
        {"ts": 1},
        {"ts": 0, "power": 2},
        {"ts": 4, "power": {}},
    ],
)
def test_malformed_history(row: object) -> None:
    cloud, _ = session({"list": [row]})
    with cloud, pytest.raises(ProtocolError):
        cloud.get_poe_power_history("p")


def test_history_rejects_missing_counts_and_duplicates() -> None:
    point = {"ts": 9, "power": 6}
    cloud, _ = session({"list": [point]}, {"list": [point, point]}, {"onlineCount": True})
    with cloud:
        with pytest.raises(ProtocolError):
            cloud.get_poe_count_history("p")
        with pytest.raises(ProtocolError):
            cloud.get_poe_power_history("p")
        with pytest.raises(ProtocolError):
            cloud.get_poe_switch_count("p")


def test_invalid_scope_and_mode_do_not_contact_cloud() -> None:
    def forbidden(request: httpx.Request) -> httpx.Response:
        pytest.fail("No requests expected")

    with SMBCloud("u", "p", transport=httpx.MockTransport(forbidden)) as cloud:
        with pytest.raises(ValueError):
            cloud.get_poe_power_history("p", "month")
        with pytest.raises(ValueError):
            cloud.get_poe_switch_count("")
        with pytest.raises(ValueError):
            cloud.get_poe_switches("p", " ")
        with pytest.raises(ValueError):
            cloud.switch("p", "d")._read({"method": "set"})


@pytest.mark.parametrize(
    "row",
    [
        {"deviceIndex": "1", "devId": "2"},
        {"deviceIndex": "1", "groupId": "other"},
        {"deviceIndex": "1", "projectId": "other"},
    ],
)
def test_group_scope_and_identity_are_checked(row: dict[str, str]) -> None:
    cloud, _ = session({"total": 1, "list": [row]})
    with cloud, pytest.raises(ProtocolError):
        cloud.get_poe_switches("P", "G")


def test_dashboard_sparse_responses() -> None:
    cloud, _ = session(
        {"total": 1, "list": [{"deviceIndex": "D", "status": "1", "groupId": 4}]},
        {"onlineCount": 3},
        {"endTs": 1000},
        {},
        {},
    )
    with cloud:
        (switch,) = cloud.get_poe_switches("P", "4")
        assert switch["online"] is True and switch["group_id"] == "4"
        assert cloud.get_poe_switch_count("P") == {"online_count": 3, "offline_count": 0}
        assert cloud.get_poe_power_history("P")["points"] == []
        with pytest.raises(ProtocolError):
            cloud.get_poe_switch_count("P")
        with pytest.raises(ProtocolError):
            cloud.get_poe_power_history("P")


@pytest.mark.parametrize(
    "data",
    [
        {"endTs": 1234567890123},
        {"endTs": 50, "list": [{"ts": 100, "power": 2}]},
        {"endTs": 123, "groupId": "other"},
        {"projectId": "other", "list": []},
    ],
)
def test_reject_inconsistent_time_or_scope(data: dict[str, Any]) -> None:
    cloud, _ = session(data)
    with cloud, pytest.raises(ProtocolError):
        cloud.get_poe_power_history("P", group_id="G")
