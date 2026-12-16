"""Alarm reads work on one page at a time and never mark messages read."""

from typing import Any

import pytest

from tplink_smbcloud.alarms import get_alarms, get_unread_count
from tplink_smbcloud.errors import ProtocolError

ALARM = {
    "enterpriseId": "e",
    "devId": "d",
    "logId": 9007199254740993,
    "readMark": 0,
    "logTime": 1700000000000,
    "msgTime": 1700000000,
    "content": "Example alarm",
    "resources": ["excluded"],
    "playback": ["excluded"],
    "token": "excluded",
}


def test_unread_count() -> None:
    def post(path: str, data: dict[str, Any]) -> int:
        assert path == "/tums/logManager/v1/getUnReadMsgCount"
        assert data == {"enterpriseId": "e"}
        return 0

    assert get_unread_count(post, "e") == 0


@pytest.mark.parametrize("value", [True, -1, "1", {"count": 1}])
def test_invalid_unread_count(value: object) -> None:
    with pytest.raises(ProtocolError):
        get_unread_count(lambda *_: value, "e")


def test_unread_alarms_one_page_with_server_side_limit() -> None:
    def post(path: str, data: dict[str, Any]) -> object:
        assert path == "/tums/logManager/v2/queryUnreadAlarmMsg"
        assert data == {
            "filterAnd": {"enterpriseId": "e", "readMark": 0},
            "start": 5,
            "limit": 10,
            "sort": [{"logTime": "desc"}],
        }
        return {"list": [ALARM], "total": 3000}

    page = get_alarms(post, "e", unread_only=True, start=5)
    assert (page["total"], page["start"], page["limit"]) == (3000, 5, 10)
    (item,) = page["list"]
    assert item["log_id"] == "9007199254740993"
    assert item["content"] == "Example alarm"
    assert (item["log_time"], item["message_time"]) == (1700000000000, 1700000000)
    assert "excluded" not in repr(page)


@pytest.mark.parametrize("only_unread", [False, True])
def test_device_filter_includes_only_requested_alarm_flags(only_unread: bool) -> None:
    def post(path: str, data: dict[str, Any]) -> object:
        assert path == "/tums/logManager/v3/queryAlarmLog"
        expected: dict[str, Any] = {"enterpriseId": "e", "devIdList": ["d"]}
        if only_unread:
            expected["readMark"] = 0
        assert data["filterAnd"] == expected
        assert (data["start"], data["limit"]) == (0, 1)
        return {"list": [{**ALARM, "readMark": 0 if only_unread else 1}], "total": 1}

    page = get_alarms(post, "e", device_id="d", unread_only=only_unread, limit=1)
    assert page["list"][0]["device_id"] == "d"


def test_default_alarm_filter_is_enterprise_wide() -> None:
    def post(path: str, data: dict[str, Any]) -> object:
        assert path == "/tums/logManager/v3/queryAlarmLog"
        assert data["filterAnd"] == {"enterpriseId": "e"}
        return {"list": [], "total": 0}

    assert get_alarms(post, "e") == {"list": [], "total": 0, "start": 0, "limit": 10}


@pytest.mark.parametrize(
    "response",
    [
        {"list": [], "total": 10},
        {"list": [ALARM], "total": 0},
        {"list": [ALARM, ALARM], "total": 2},
        {"list": [{**ALARM, "enterpriseId": "other"}], "total": 1},
        {"list": [{**ALARM, "devId": "other"}], "total": 1},
        {"list": [{**ALARM, "readMark": 1}], "total": 1},
        {"list": [{**ALARM, "readMark": False}], "total": 1},
        {"list": [{**ALARM, "content": {"token": "excluded"}}], "total": 1},
    ],
)
def test_invalid_pages_and_ignored_filters_fail(response: object) -> None:
    with pytest.raises(ProtocolError):
        get_alarms(lambda *_: response, "e", device_id="d", unread_only=True)


@pytest.mark.parametrize(
    "kwargs", [{"limit": 0}, {"start": -1}, {"limit": True}, {"unread_only": 1}, {"device_id": ""}]
)
def test_invalid_arguments_are_local(kwargs: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        get_alarms(lambda *_: pytest.fail("unexpected call"), "e", **kwargs)
