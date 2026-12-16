"""Read project-level PoE statistics from the web console's switch dashboard."""

from __future__ import annotations

import math
from collections.abc import Callable
from typing import Any

from ._validation import require_id
from .discovery import _optional_id
from .errors import ProtocolError
from .telemetry import HISTORY_MODES

_Post = Callable[[str, dict[str, Any]], object]
_STATS = "/tums/stats/v2/"


def _object(value: object) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ProtocolError("Expected an object in PoE statistics")
    return value


def _count(value: object, field: str) -> int:
    if type(value) is int and value >= 0:
        return value
    if isinstance(value, str) and value.isascii() and value.isdecimal() and len(value) <= 20:
        return int(value)
    raise ProtocolError(f"Invalid {field} in PoE statistics")


def _power(value: object) -> float | None:
    if value is None:
        return None
    if type(value) in (int, float, str):
        try:
            watts = float(str(value))
        except (ValueError, OverflowError):
            pass
        else:
            if math.isfinite(watts) and watts >= 0:
                return watts
    raise ProtocolError("Invalid power in PoE statistics")


def _scope(project_id: str, group_id: str | None) -> dict[str, str]:
    return {
        "projectId": require_id(project_id, "project_id"),
        "groupId": "-1" if group_id is None else require_id(group_id, "group_id"),
    }


def get_poe_switch_count(post: _Post, project_id: str, group_id: str | None) -> dict[str, int]:
    result = _object(post(_STATS + "getPoeSwitchCount", _scope(project_id, group_id)))
    _check_scope(result, project_id, group_id)
    if not ("onlineCount" in result or "offlineCount" in result):
        raise ProtocolError("Missing PoE switch counts")
    return {
        "online_count": _count(result.get("onlineCount", 0), "onlineCount"),
        "offline_count": _count(result.get("offlineCount", 0), "offlineCount"),
    }


def _check_scope(row: dict[str, Any], project_id: str, group_id: str | None) -> None:
    if _optional_id(row, "projectId") not in (None, project_id):
        raise ProtocolError("PoE statistics returned for a different project")
    if group_id not in (None, "-1") and _optional_id(row, "groupId") not in (None, group_id):
        raise ProtocolError("PoE statistics returned for a different group")


def _switch(row: dict[str, Any], project_id: str, group_id: str | None) -> dict[str, Any]:
    _check_scope(row, project_id, group_id)
    index = _optional_id(row, "deviceIndex")
    dev_id = _optional_id(row, "devId")
    if index and dev_id and index != dev_id:
        raise ProtocolError("Conflicting IDs in PoE statistics")
    device_id = index or dev_id
    fields = {}
    for key, target in (
        ("deviceName", "name"),
        ("ip", "ip"),
        ("mac", "mac"),
        ("location", "location"),
        ("groupName", "group_name"),
    ):
        value = row.get(key)
        if value is not None and not isinstance(value, str):
            raise ProtocolError(f"Invalid {key} in PoE statistics")
        fields[target] = value
    if not (device_id or (fields["mac"] or "").strip()):
        raise ProtocolError("Missing switch ID and MAC address in PoE statistics")
    status = row.get("status")
    if status is not None and type(status) is not int:
        status = _count(status, "status")
    return {
        **fields,
        "group_id": _optional_id(row, "groupId"),
        "device_id": device_id,
        "project_id": project_id,
        "device_status": status,
        "online": {0: False, 1: True}.get(status) if status is not None else None,
        "power_w": _power(row.get("power")),
    }


def get_poe_switches(post: _Post, project_id: str, group_id: str | None) -> list[dict[str, Any]]:
    params = _scope(project_id, group_id)
    switches: list[dict[str, Any]] = []
    seen: set[str] = set()
    total: int | None = None
    while total is None or len(switches) < total:
        page = _object(
            post(
                _STATS + "getPoeSwitchList",
                {
                    "filterAnd": params,
                    "start": len(switches),
                    "limit": 50,
                },
            )
        )
        _check_scope(page, project_id, group_id)
        count = _count(page.get("total"), "total")
        if total is not None and count != total:
            raise ProtocolError("PoE switch count changed during pagination")
        total = count
        rows = page.get("list")
        if not isinstance(rows, list) or len(switches) + len(rows) > total or (not rows and total):
            raise ProtocolError("Invalid or incomplete PoE switch page")
        for row in rows:
            switch = _switch(_object(row), project_id, group_id)
            key = str(switch["device_id"] or switch["mac"]).casefold()
            if key in seen:
                raise ProtocolError("Repeated switch in PoE statistics")
            switches.append(switch)
            seen.add(key)
    return switches


def history(
    post: _Post, project_id: str, group_id: str | None, mode: str, *, counts: bool
) -> dict[str, Any]:
    """Keep missing samples distinct from zero watts or zero devices."""
    if mode not in HISTORY_MODES:
        raise ValueError("mode must be hour, halfday, day or week")
    path = "getPoeCountHistory" if counts else "getAllPoePowerHistory"
    data = _object(post(_STATS + path, {**_scope(project_id, group_id), "mode": mode}))
    _check_scope(data, project_id, group_id)
    end = None if data.get("endTs") is None else _count(data["endTs"], "endTs")
    if end is not None and not 0 < end < 100_000_000_000:
        raise ProtocolError("Expected PoE end timestamp in seconds")
    rows = data.get("list", [] if end is not None else None)
    if not isinstance(rows, list):
        raise ProtocolError("Missing PoE history list")
    points: dict[int, dict[str, Any]] = {}
    for item in rows:
        row = _object(item)
        ts = _count(row.get("ts"), "timestamp")
        if not 0 < ts < 100_000_000_000 or ts in points or (end is not None and ts > end):
            raise ProtocolError("Invalid or repeated PoE timestamp")
        point: dict[str, Any] = {"ts": ts}
        if counts:
            for key, dest in (
                ("normalPowerCount", "normal_count"),
                ("highPowerCount", "high_count"),
            ):
                if key not in row:
                    raise ProtocolError("Missing PoE switch count in history")
                point[dest] = None if row[key] is None else _count(row[key], key)
        else:
            if "power" not in row:
                raise ProtocolError("Missing power in PoE history")
            point["power_w"] = _power(row["power"])
        points[ts] = point
    return {
        "mode": mode,
        "end_ts": end,
        "points": [points[t] for t in sorted(points)],
    }
