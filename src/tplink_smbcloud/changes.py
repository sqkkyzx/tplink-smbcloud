"""Offline, single-target configuration plans and verified results."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Literal, TypeAlias

from ._metadata import validate_comment, validate_name
from ._validation import require_id

_Value = str | bool | float
_Rate = int | float | str
_FIELDS = {
    "set-poe": {"enabled"},
    "set-port-enabled": {"enabled"},
    "set-rate-limit": {"ingress_mbps", "egress_mbps"},
    "clear-rate-limit": set(),
    "set-port-comment": {"comment"},
    "rename-device": {"name"},
}


def _rate(value: _Rate) -> float:
    # A strictly decimal representation keeps the CLI and SDK on the same 1 kb/s grid.
    if type(value) not in (int, float, str) or not re.fullmatch(
        r"[0-9]{1,5}(?:\.[0-9]{1,3})?", str(value)
    ):
        raise ValueError("Use a nonnegative Mb/s rate with at most three decimal places")
    rate = float(value)
    if rate > 10_000:
        raise ValueError("Rate exceeds the supported 10 Gb/s maximum")
    return rate


@dataclass(frozen=True, slots=True)
class ChangePlan:
    """One offline intent. Only scalar data is stored, so a preview cannot be mutated."""

    project_id: str
    device_id: str
    action: str
    port_id: int | None = None
    enabled: bool | None = None
    ingress_mbps: _Rate | None = None
    egress_mbps: _Rate | None = None
    comment: str | None = None
    name: str | None = None

    def __post_init__(self) -> None:
        require_id(self.project_id, "project_id")
        require_id(self.device_id, "device_id")
        if not isinstance(self.action, str) or self.action not in _FIELDS:
            raise ValueError("Unsupported configuration action")
        if self.action == "rename-device":
            if self.port_id is not None:
                raise ValueError("A device rename does not take a port")
        elif type(self.port_id) is not int or not 1 <= self.port_id <= 65535:
            raise ValueError("Select one physical port using a positive integer")

        self._validate_arguments()

    def _validate_arguments(self) -> None:
        allowed = _FIELDS[self.action]
        supplied = {
            field
            for field in ("enabled", "ingress_mbps", "egress_mbps", "comment", "name")
            if getattr(self, field) is not None
        }
        if not supplied <= allowed or (allowed and not supplied):
            raise ValueError("Missing or incompatible arguments for this action")
        if self.enabled is not None and type(self.enabled) is not bool:
            raise ValueError("enabled must be True or False")
        if self.comment is not None:
            validate_comment(self.comment)
        if self.name is not None:
            validate_name(self.name)
        for field in ("ingress_mbps", "egress_mbps"):
            value = getattr(self, field)
            if value is not None:
                object.__setattr__(self, field, _rate(value))

    @property
    def changes(self) -> dict[str, _Value]:
        """Requested fields in the same units and spelling as the read APIs."""
        if self.enabled is not None:
            if self.action == "set-poe":
                return {"poe_state": "on" if self.enabled else "off"}
            return {"enabled": self.enabled}
        if self.name is not None:
            return {"name": self.name}
        if self.comment is not None:
            return {"comment": self.comment}
        if self.action == "clear-rate-limit":
            return {"ingress_limit_mbps": 0.0, "egress_limit_mbps": 0.0}
        return {
            key: float(value)
            for key, value in (
                ("ingress_limit_mbps", self.ingress_mbps),
                ("egress_limit_mbps", self.egress_mbps),
            )
            if value is not None
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "project_id": self.project_id,
            "device_id": self.device_id,
            "action": self.action,
            "port_id": self.port_id,
            "changes": self.changes,
        }


def plan_change(
    project_id: str,
    device_id: str,
    action: str,
    *,
    port_id: int | None = None,
    enabled: bool | None = None,
    ingress_mbps: _Rate | None = None,
    egress_mbps: _Rate | None = None,
    comment: str | None = None,
    name: str | None = None,
) -> ChangePlan:
    """Validate a CLI action offline. Device capabilities are checked only when applied."""
    return ChangePlan(
        project_id,
        device_id,
        action,
        port_id=port_id,
        enabled=enabled,
        ingress_mbps=ingress_mbps,
        egress_mbps=egress_mbps,
        comment=comment,
        name=name,
    )


@dataclass(frozen=True, slots=True)
class ChangeResult:
    """Only confirmed states are returned. An unchanged target requires no write."""

    project_id: str
    device_id: str
    action: str
    port_id: int | None
    before: dict[str, _Value]
    after: dict[str, _Value]
    changed: bool
    verified: bool = True


PoeRecoveryReason: TypeAlias = Literal["unsupported", "unknown", "missing_power", "below_threshold"]


@dataclass(frozen=True, slots=True)
class PoeRecoveryResult:
    """Preflight readings and outcome. Verification covers the setting only."""

    project_id: str
    device_id: str
    port_id: int
    poe_state: str
    power_w: float | None
    action: Literal["repower", "enable", "skipped"]
    accepted: bool
    verified: bool
    reason: PoeRecoveryReason | None = None
