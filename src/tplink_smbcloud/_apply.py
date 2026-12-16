"""Serialized switch operations. Verify settings by readback and never retry writes."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from typing import TYPE_CHECKING, Any, TypeVar

from . import _metadata, telemetry
from .changes import ChangePlan, ChangeResult, PoeRecoveryResult, plan_change
from .errors import DeviceError, PoeRecoveryContext, SMBCloudError, WriteOutcomeUnknown
from .ports import Port, format_ports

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


def _check_panel(
    switch: Switch,
    total: int,
    ports: dict[int, Port],
    *,
    poe: bool,
    enabling: bool = False,
) -> None:
    if any(port.lag_id != 0 for port in ports.values()):
        raise DeviceError("Cannot configure a LAG member or a port with unknown LAG membership")
    panel = switch._read({"method": "get", "port": {"table": "pv"}})
    words = telemetry.panel_words(ports, panel, expected_total=total)
    for port_id, port in ports.items():
        _check_flags(port, words[port_id], poe=poe, enabling=enabling)


def _check_flags(port: Port, flags: int, *, poe: bool, enabling: bool) -> None:
    if flags & 1 or flags & (1 << 10):
        raise DeviceError("Cannot change an uplink or an aggregation-blocked port")
    if enabling and (port.loop_blocked or flags & (1 << 14)):
        raise DeviceError("Cannot enable a loop-blocked port")
    # The panel can report no power on an enabled port with no load. Only
    # check support here. The configured state comes exclusively from pl.
    if poe and ((flags >> 12) & 3) in (0, 1):
        raise DeviceError("Port panel does not confirm PoE support")
    if bool(flags & (1 << 16)) != port.enabled:
        raise DeviceError("Port status changed during preflight. Refresh the port table")


def _configuration(port: Port) -> dict[str, Any]:
    return {field: getattr(port, field) for field in _CONFIG}


@contextmanager
def _write_context(context: PoeRecoveryContext | None) -> Iterator[None]:
    """Attach only the recovery snapshot, after preflight, without changing the exception."""
    try:
        yield
    except SMBCloudError as exc:
        if context is not None:
            exc.context = context
        raise


def _port(
    switch: Switch,
    plan: ChangePlan,
    total: int,
    before: Port,
    *,
    recovery: PoeRecoveryContext | None = None,
) -> ChangeResult:
    port_id = before.port_id
    patch = _patch(plan, before)
    if not patch:
        return _result(plan, before, before)
    if plan.action == "set-poe" and before.power_w is None:
        raise DeviceError("Cannot change PoE without a power reading")
    _check_panel(
        switch,
        total,
        {port_id: before},
        poe=plan.action == "set-poe",
        enabling=plan.action == "set-port-enabled" and plan.enabled is True,
    )
    expected = {**_configuration(before), **plan.changes}

    def read() -> dict[str, Any]:
        count, port = switch._single_port(port_id)
        if count != total:
            raise DeviceError("Port count changed after the write")
        return _configuration(port)

    with _write_context(recovery):
        switch._set_port(port_id, patch)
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
        total, before = switch._single_port(plan.port_id)
        return _port(switch, plan, total, before)


def _cycle(
    switch: Switch,
    total: int,
    selected: dict[int, Port],
    minimum: float,
    *,
    recovery: PoeRecoveryContext | None = None,
) -> None:
    for port_id, port in selected.items():
        if port.poe_state != "on":
            raise DeviceError(f"PoE is not confirmed on for port {port_id}")
        if port.power_w is None or port.power_w < minimum:
            raise DeviceError(f"Missing or insufficient power reading on port {port_id}")
    _check_panel(switch, total, selected, poe=True)
    ids = tuple(selected)
    with _write_context(recovery):
        switch._write_ports(
            ids, {"method": "do", "port": {"port_poe_reload": {"id": format_ports(ids)}}}
        )


def repower(switch: Switch, ids: tuple[int, ...], minimum: float) -> None:
    if len(ids) == 1:
        total, port = switch._single_port(ids[0])
        _cycle(switch, total, {port.port_id: port}, minimum)
        return
    ports = {port.port_id: port for port in switch.get_ports()}
    for port_id in ids:
        if port_id not in ports:
            raise DeviceError(f"Port {port_id} is missing from this switch")
    _cycle(switch, len(ports), {port_id: ports[port_id] for port_id in ids}, minimum)


def recover_poe(switch: Switch, port_id: int, minimum: float) -> PoeRecoveryResult:
    total, port = switch._single_port(port_id)
    snapshot = (switch.project_id, switch.device_id, port_id, port.poe_state, port.power_w)
    # A port without PoE usually has no power reading either. Classify the state first.
    if port.poe_state == "unsupported":
        return PoeRecoveryResult(*snapshot, "skipped", False, False, "unsupported")
    if port.poe_state == "unknown":
        return PoeRecoveryResult(*snapshot, "skipped", False, False, "unknown")
    if port.poe_state not in ("on", "off"):
        raise DeviceError("Unexpected PoE state during recovery")
    if port.power_w is None:
        return PoeRecoveryResult(*snapshot, "skipped", False, False, "missing_power")

    context = PoeRecoveryContext(
        action="enable" if port.poe_state == "off" else "repower",
        port_id=port_id,
        poe_state=port.poe_state,
        power_w=port.power_w,
    )
    if context["action"] == "enable":
        plan = plan_change(
            switch.project_id, switch.device_id, "set-poe", port_id=port_id, enabled=True
        )
        change = _port(switch, plan, total, port, recovery=context)
        return PoeRecoveryResult(*snapshot, "enable", change.changed, change.verified)
    if port.power_w < minimum:
        return PoeRecoveryResult(*snapshot, "skipped", False, False, "below_threshold")
    _cycle(switch, total, {port_id: port}, minimum, recovery=context)
    return PoeRecoveryResult(*snapshot, "repower", True, False)
