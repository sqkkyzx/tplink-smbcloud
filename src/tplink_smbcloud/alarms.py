"""Read-only alarm queries. Signed media links and attachments stay out of results."""

from __future__ import annotations

from typing import Any

from ._validation import require_id
from .discovery import (
    _identifier,
    _integer,
    _object,
    _optional_id,
    _optional_int,
    _optional_text,
    _Post,
)
from .errors import ProtocolError


def get_unread_count(post: _Post, enterprise_id: str) -> int:
    """Return the console's unread message count for the enterprise."""
    params = {"enterpriseId": require_id(enterprise_id, "enterprise_id")}
    count = post("/tums/logManager/v1/getUnReadMsgCount", params)
    if type(count) is not int or count < 0:
        raise ProtocolError("Invalid unread message count")
    return count


def _alarm_page(page: dict[str, Any], start: int, limit: int) -> tuple[int, list[Any]]:
    total = _integer(page, "total")
    rows = page.get("list")
    if (
        total < 0
        or not isinstance(rows, list)
        or len(rows) > limit
        or (rows and start + len(rows) > total)
        or (not rows and start < total)
    ):
        raise ProtocolError("Inconsistent alarm page")
    return total, rows


def get_alarms(
    post: _Post,
    enterprise_id: str,
    *,
    device_id: str | None = None,
    unread_only: bool = False,
    start: int = 0,
    limit: int = 10,
) -> dict[str, Any]:
    """Return one page. Advance by len(page["list"]) as the server may cap the limit."""
    filters: dict[str, Any] = {"enterpriseId": require_id(enterprise_id, "enterprise_id")}
    if type(start) is not int or start < 0 or type(limit) is not int or limit < 1:
        raise ValueError("start must be a nonnegative integer and limit a positive integer")
    if type(unread_only) is not bool:
        raise ValueError("unread_only must be True or False")
    if device_id is not None:
        filters["devIdList"] = [require_id(device_id, "device_id")]
    if unread_only:
        filters["readMark"] = 0
    path = (
        "/tums/logManager/v2/queryUnreadAlarmMsg"
        if unread_only and device_id is None
        else "/tums/logManager/v3/queryAlarmLog"
    )
    page = _object(
        post(
            path,
            {
                "filterAnd": filters,
                "start": start,
                "limit": limit,
                "sort": [{"logTime": "desc"}],
            },
        )
    )
    total, rows = _alarm_page(page, start, limit)
    alarms = []
    seen: set[str] = set()
    for row in map(_object, rows):
        log_id = _identifier(row, "logId")
        if log_id in seen:
            raise ProtocolError("Repeated log ID on the same alarm page")
        seen.add(log_id)
        if _identifier(row, "enterpriseId") != enterprise_id:
            raise ProtocolError("Alarm returned for a different enterprise")
        device = _optional_id(row, "devId")
        if device_id is not None and device != device_id:
            raise ProtocolError("Alarm response did not honor the device filter")
        read_mark = _integer(row, "readMark")
        if unread_only and read_mark != 0:
            raise ProtocolError("Alarm response did not honor the unread filter")
        alarms.append(
            {
                "log_id": log_id,
                "enterprise_id": enterprise_id,
                "project_id": _optional_id(row, "projectId"),
                "project_name": _optional_text(row, "projectName"),
                "region_id": _optional_id(row, "regionId"),
                "region_name": _optional_text(row, "regionName"),
                "device_id": device,
                "device_name": _optional_text(row, "alarmDeviceName"),
                "alarm_level": _optional_int(row, "alarmLevel"),
                "alarm_type": _optional_int(row, "alarmType"),
                "content": _optional_text(row, "content"),
                "log_time": _optional_int(row, "logTime"),
                "message_time": _optional_int(row, "msgTime"),
                "read_mark": read_mark,
            }
        )
    return {"total": total, "start": start, "limit": limit, "list": alarms}
