"""Join optional switch telemetry and summarize measured PoE output."""

from __future__ import annotations

import math
from dataclasses import dataclass, replace
from typing import Any

from .errors import ProtocolError
from .ports import Port, _mbps, _number, normalize_ports

HISTORY_MODES = ("hour", "halfday", "day", "week")


@dataclass(frozen=True, slots=True)
class SpeedPoint:
    """A historical reading in KB/s at a Unix timestamp in seconds."""

    ts: int
    up_kbytes_s: float | None
    down_kbytes_s: float | None


@dataclass(frozen=True, slots=True)
class PortHistory:
    """A single port's speed history. The end timestamp is also in Unix seconds."""

    port_id: int
    mode: str
    end_ts: int
    points: tuple[SpeedPoint, ...]


@dataclass(frozen=True, slots=True)
class PoeSummary:
    """Measured port output, excluding switch overhead. All port lists contain IDs."""

    total_ports: int
    supported_ports: int
    enabled_ports: int
    powered_ports: int
    measured_ports: int
    missing_ports: tuple[int, ...]
    unknown_ports: tuple[int, ...]
    total_power_w: float | None
    complete: bool


def _indexed(ports: list[Port]) -> dict[int, Port]:
    indexed = {p.port_id: p for p in ports}
    if len(indexed) != len(ports):
        raise ProtocolError("Duplicate port in switch snapshot")
    return indexed


def _rows(
    device: dict[str, Any], table: str, ports: dict[int, Port], expected_total: int | None = None
) -> dict[int, str]:
    port = device.get("port") if isinstance(device, dict) else None
    if not isinstance(port, dict) or not isinstance(port.get("count"), dict):
        raise ProtocolError(f"Expected a {table} port table with counts")
    total = _number(port["count"].get(table), "port count")
    rows = port.get(table)
    # A targeted pl window gives us the switch's total and only the requested IDs.
    expected = len(ports) if expected_total is None else expected_total
    if total != expected or not isinstance(rows, list):
        raise ProtocolError(f"Inconsistent {table} port table")
    result: dict[int, str] = {}
    for row in rows:
        if not isinstance(row, dict) or not row:
            raise ProtocolError(f"Malformed {table} port entry")
        for key, value in row.items():
            if not isinstance(key, str) or not isinstance(value, str):
                raise ProtocolError(f"Malformed {table} port data")
            port_id = _number(key.removeprefix(f"{table}_"), "port ID")
            if key != f"{table}_{port_id}" or port_id == 0 or port_id in result:
                raise ProtocolError(f"Unexpected or repeated {table} port ID")
            if not value:
                raise ProtocolError(f"Empty slot in full {table} port table")
            result[port_id] = value
    if len(result) != total or ports.keys() - result.keys():
        raise ProtocolError(f"Incomplete {table} port table")
    return result


def panel_words(
    ports: dict[int, Port], device: dict[str, Any], *, expected_total: int | None = None
) -> dict[int, int]:
    """Decode the complete pv table for both telemetry and port write preflight."""
    words = {}
    for port_id, row in _rows(device, "pv", ports, expected_total).items():
        fields = row.split(";")
        if len(fields) < 2:
            raise ProtocolError("Truncated port overview")
        # The panel word has 17 bits. Newer firmware appends fields after it.
        word = _number(fields[3] if len(fields) >= 4 else fields[-1], "overview status")
        if word >= 1 << 17:
            raise ProtocolError("Unsupported port overview status width")
        words[port_id] = word
    return words


def _overview(ports: dict[int, Port], device: dict[str, Any]) -> None:
    for port_id, word in panel_words(ports, device).items():
        poe_enabled = ((word >> 12) & 3) == 3
        ports[port_id] = replace(
            ports[port_id],
            is_uplink=bool(word & 1),
            poe_abnormal=bool(word & (1 << 11)) if poe_enabled else None,
        )


def _traffic(ports: dict[int, Port], device: dict[str, Any]) -> None:
    for port_id, row in _rows(device, "ps", ports).items():
        fields = row.split(",")
        if len(fields) != 3 or _number(fields[0], "traffic port ID") != port_id:
            raise ProtocolError("Malformed or mismatched port speed entry")
        ports[port_id] = replace(
            ports[port_id], up_mbps=_mbps(fields[1]), down_mbps=_mbps(fields[2])
        )


def _comments(ports: dict[int, Port], rows: object) -> None:
    if not isinstance(rows, list) or len(rows) != len(ports):
        raise ProtocolError("Expected the port information list for this switch")
    seen: set[int] = set()
    for row in rows:
        if not isinstance(row, dict):
            raise ProtocolError("Invalid port information entry")
        port_id = _number(row.get("portId"), "port ID")
        if port_id not in ports or port_id in seen:
            raise ProtocolError("Unexpected or repeated port information ID")
        seen.add(port_id)
        comment = row.get("portComment")
        device = row.get("connectedDeviceType")
        if device is not None and not isinstance(device, dict):
            raise ProtocolError("Invalid connected device type")
        name = device.get("connectedDeviceName") if device else None
        if any(v is not None and not isinstance(v, str) for v in (name, comment)):
            raise ProtocolError("Invalid port metadata")
        ports[port_id] = replace(ports[port_id], comment=comment, connected_device_type=name)


def enrich_ports(
    ports: list[Port],
    *,
    overview: dict[str, Any] | None = None,
    traffic: dict[str, Any] | None = None,
    comments: object = None,
) -> list[Port]:
    """Join complete pv, ps and cloud metadata snapshots by physical port ID."""
    indexed = _indexed(ports)
    if overview is not None:
        _overview(indexed, overview)
    if traffic is not None:
        _traffic(indexed, traffic)
    if comments is not None:
        _comments(indexed, comments)
    return list(indexed.values())


def _timestamp(value: object) -> int:
    stamp = _number(value, "history timestamp")
    if stamp >= 100_000_000_000:
        raise ProtocolError("Expected a Unix timestamp in seconds")
    return stamp


def _rate(value: object) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ProtocolError("Invalid historical speed")
    try:
        rate = float(value)
    except OverflowError:
        raise ProtocolError("Historical speed outside supported range") from None
    if not math.isfinite(rate) or rate < 0:
        raise ProtocolError("Invalid historical speed")
    return rate


def parse_history(result: object, port_id: int, mode: str) -> PortHistory:
    """Parse a getDeviceInterfaceSpeedSequence result. Preserve gaps and zeros."""
    normalize_ports([port_id])
    if mode not in HISTORY_MODES:
        raise ValueError("Expected hour, halfday, day or week")
    if not isinstance(result, dict) or not isinstance(result.get("sequences"), list):
        raise ProtocolError("Expected switch port history")
    end_ts = _timestamp(result.get("endTs"))
    points: list[SpeedPoint] = []
    for row in result["sequences"]:
        if not isinstance(row, dict) or "upSpeed" not in row or "downSpeed" not in row:
            raise ProtocolError("Invalid port history point")
        ts = _timestamp(row.get("ts"))
        if ts > end_ts or (points and ts <= points[-1].ts):
            raise ProtocolError("Inconsistent port history timestamps")
        points.append(SpeedPoint(ts, _rate(row["upSpeed"]), _rate(row["downSpeed"])))
    return PortHistory(port_id, mode, end_ts, tuple(points))


def summarize_poe(ports: list[Port]) -> PoeSummary:
    """Count configured PoE separately from observed draw and report incomplete sums."""
    candidates = [p for p in _indexed(ports).values() if p.poe_state != "unsupported"]
    missing = tuple(sorted(p.port_id for p in candidates if p.power_w is None))
    unknown = tuple(sorted(p.port_id for p in candidates if p.poe_state not in ("on", "off")))
    watts = [p.power_w for p in candidates if p.power_w is not None]
    return PoeSummary(
        total_ports=len(ports),
        supported_ports=len(candidates) - len(unknown),
        enabled_ports=sum(p.poe_state == "on" for p in candidates),
        powered_ports=sum(w > 0 for w in watts),
        measured_ports=len(watts),
        missing_ports=missing,
        unknown_ports=unknown,
        total_power_w=round(math.fsum(watts), 1) if watts else None,
        complete=not missing and not unknown,
    )
