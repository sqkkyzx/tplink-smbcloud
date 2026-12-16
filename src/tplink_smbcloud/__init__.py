"""Python SDK for the domestic TP-Link SMBCloud web console."""

from .changes import ChangePlan, ChangeResult, PoeRecoveryReason, PoeRecoveryResult, plan_change
from .client import RepowerPlan, RepowerResult, SMBCloud, Switch, plan_repower
from .discovery import Device, Enterprise, Project
from .errors import (
    AuthenticationError,
    CloudError,
    DeviceError,
    PoeRecoveryContext,
    ProtocolError,
    RequestError,
    SMBCloudError,
    VerificationRequired,
    WriteOutcomeUnknown,
)
from .ports import Port
from .switch_config import (
    LAG,
    VLAN,
    DHCPSnooping,
    LAGCapacity,
    LoopDetection,
    NetworkInterface,
    VLANMode,
)
from .telemetry import PoeSummary, PortHistory, SpeedPoint, summarize_poe

__all__ = [
    "AuthenticationError",
    "ChangePlan",
    "ChangeResult",
    "CloudError",
    "DHCPSnooping",
    "Device",
    "DeviceError",
    "Enterprise",
    "LAG",
    "LAGCapacity",
    "LoopDetection",
    "NetworkInterface",
    "PoeRecoveryContext",
    "PoeRecoveryReason",
    "PoeRecoveryResult",
    "PoeSummary",
    "Port",
    "PortHistory",
    "Project",
    "ProtocolError",
    "RepowerPlan",
    "RepowerResult",
    "RequestError",
    "SMBCloud",
    "SMBCloudError",
    "SpeedPoint",
    "Switch",
    "VLAN",
    "VLANMode",
    "VerificationRequired",
    "WriteOutcomeUnknown",
    "plan_change",
    "plan_repower",
    "summarize_poe",
]
