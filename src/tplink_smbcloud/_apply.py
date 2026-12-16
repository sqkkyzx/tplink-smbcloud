"""One configuration write at most, followed by an independent readback."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from typing import TYPE_CHECKING, Any, TypeVar

from . import _metadata, telemetry
from .changes import ChangePlan, ChangeResult
from .errors import DeviceError, SMBCloudError, WriteOutcomeUnknown
from .ports import Port

if TYPE_CHECKING:
    from .client import Switch

_State = TypeVar("_State")
_MAX_MBPS = {"10M": 10, "100M": 100, "1000M": 1000, "2500M": 2500, "5000M": 5000, "10G": 10000}
# Only compare configuration. Link speed, power draw and other live values can change.
_CONFIG = (
    "enabled",
    "poe_state",
    "pvid",
    "port_type",
    "lag_id",
    "negotiation",
    "loop_enabled",
    "power_alert_w",
    "permanent_poe",
    "fast_poe",
    "terminal_detection",
    "ingress_limit_mbps",
    "egress_limit_mbps",
)


def _result(plan: ChangePlan, before: object, after: object) -> ChangeResult:
    old = {key: getattr(before, key) for key in plan.changes}
    new = {key: getattr(after, key) for key in plan.changes}
    return ChangeResult(
        plan.project_id, plan.device_id, plan.action, plan.port_id, old, new, old != new
    )


def _verify(read: Callable[[], _State], expected: _State) -> _State:
    try:
        actual = read()
    except (SMBCloudError, ValueError) as exc:
        raise WriteOutcomeUnknown(
            "Write acknowledged but readback failed. Check the target before any further action",
            code=getattr(exc, "code", None),
        ) from None
    if actual != expected:
        raise WriteOutcomeUnknown(
            "Configuration readback differs from the expected state. Do not repeat the write"
        )
    return actual


def _rename(switch: Switch, plan: ChangePlan, name: str) -> ChangeResult:
    def read() -> _metadata.NameState:
        return _metadata.read_name(switch._session, switch.project_id, switch.device_id)

    before = read()
    if before.name == name:
        return _result(plan, before, before)
    _metadata.write_name(switch._session, switch.project_id, switch.device_id, before, name)
    return _result(plan, before, _verify(read, replace(before, name=name)))


def _comment(switch: Switch, plan: ChangePlan, port_id: int, comment: str) -> ChangeResult:
    def read() -> _metadata.CommentState:
        return _metadata.read_comment(switch._session, switch.project_id, switch.device_id, port_id)

    # Cloud metadata may exist independently of a physical port.
    switch.get_poe_status(port_id)
    before = read()
    if before.comment == comment:
        return _result(plan, before, before)
    _metadata.write_comment(
        switch._session, switch.project_id, switch.device_id, port_id, before, comment
    )
    return _result(plan, before, _verify(read, replace(before, comment=comment)))


def _patch(plan: ChangePlan, port: Port) -> dict[str, str]:
    if plan.action == "set-poe":
        if port.poe_state not in ("on", "off"):
            raise DeviceError("PoE support and state must be known before changing power")
        desired = "on" if plan.enabled else "off"
        return {} if port.poe_state == desired else {"poe_state": desired}
    if plan.action == "set-port-enabled":
        if port.enabled == plan.enabled:
            return {}
        return {"enable": "on" if plan.enabled else "off"}

    changes = plan.changes
    fields = {}
    for direction in ("ingress", "egress"):
        key = f"{direction}_limit_mbps"
        if key not in changes:
            continue
        current = getattr(port, key)
        if current is None:
            raise DeviceError("Cannot change an unknown rate limit")
        rate = float(changes[key])
        if rate == current:
            continue
        if rate > _MAX_MBPS.get(port.max_speed or "", 0):
            raise DeviceError("Port maximum speed is unknown or lower than the requested rate")
        # Decimal Mb/s -> whole kb/s -> lowercase hex. Input precision was validated offline.
        fields[f"{direction}_bandwidth"] = format(round(rate * 1000), "x")
    return fields


def _check_panel(switch: Switch, ports: dict[int, Port], port: Port, plan: ChangePlan) -> None:
    if port.lag_id != 0:
        raise DeviceError("Cannot configure a LAG member or a port with unknown LAG membership")
    panel = switch._read({"method": "get", "port": {"table": "pv"}})
    flags = telemetry.panel_words(ports, panel)[port.port_id]
    if flags & 1 or flags & (1 << 10):
        raise DeviceError("Cannot change an uplink or an aggregation-blocked port")
    if (
        plan.action == "set-port-enabled"
        and plan.enabled
        and (port.loop_blocked or flags & (1 << 14))
    ):
        raise DeviceError("Cannot enable a loop-blocked port")
    # The panel can report no power on an enabled port with no load. Only
    # check support here. The configured state comes exclusively from pl.
    if plan.action == "set-poe" and ((flags >> 12) & 3) in (0, 1):
        raise DeviceError("Port panel does not confirm PoE support")
    if bool(flags & (1 << 16)) != port.enabled:
        raise DeviceError("Port status changed during preflight. Refresh the port table")


def _configuration(port: Port) -> dict[str, Any]:
    return {field: getattr(port, field) for field in _CONFIG}


def _port(switch: Switch, plan: ChangePlan, port_id: int) -> ChangeResult:
    ports = {port.port_id: port for port in switch.get_ports()}
    if port_id not in ports:
        raise DeviceError(f"Port {port_id} is missing from this switch")
    before = ports[port_id]
    patch = _patch(plan, before)
    if not patch:
        return _result(plan, before, before)
    _check_panel(switch, ports, before, plan)
    expected = {**_configuration(before), **plan.changes}
    switch._set_port(port_id, patch)

    def read() -> dict[str, Any]:
        return _configuration(switch.get_poe_status(port_id))

    actual = _verify(read, expected)
    return ChangeResult(
        plan.project_id,
        plan.device_id,
        plan.action,
        port_id,
        {key: getattr(before, key) for key in plan.changes},
        {key: actual[key] for key in plan.changes},
        changed=True,
    )


def apply_change(switch: Switch, plan: ChangePlan) -> ChangeResult:
    if type(plan) is not ChangePlan or (plan.project_id, plan.device_id) != (
        switch.project_id,
        switch.device_id,
    ):
        raise ValueError("A matching single-target change plan is required")
    with switch._session.serialized():
        if plan.name is not None:
            return _rename(switch, plan, plan.name)
        if plan.port_id is None:
            raise ValueError("Missing port ID")
        if plan.comment is not None:
            return _comment(switch, plan, plan.port_id, plan.comment)
        return _port(switch, plan, plan.port_id)
