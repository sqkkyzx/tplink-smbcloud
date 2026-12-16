"""Public errors. Never copy server bodies or authentication headers into messages."""

from typing import Literal, TypedDict


class PoeRecoveryContext(TypedDict):
    """Pre-write data for a failed recovery attempt. It cannot confirm execution."""

    action: Literal["enable", "repower"]
    port_id: int
    poe_state: str
    power_w: float


class SMBCloudError(Exception):
    """Base error for remote operations. Local argument mistakes raise ValueError."""

    def __init__(self, message: str, *, code: int | None = None) -> None:
        self.code = code
        self.context: PoeRecoveryContext | None = None
        super().__init__(message if code is None else f"{message} (code={code})")


class AuthenticationError(SMBCloudError):
    """Login, account selection, or session authentication failed."""


class VerificationRequired(AuthenticationError):
    """An interactive sign-in step is required. Do not retry automatically."""


class CloudError(SMBCloudError):
    """The cloud rejected the request."""


class DeviceError(SMBCloudError):
    """The switch rejected the command or its preflight check failed."""


class ProtocolError(SMBCloudError):
    """A response was malformed or could not be interpreted safely."""


class RequestError(SMBCloudError):
    """An HTTP or network failure occurred."""


class WriteOutcomeUnknown(SMBCloudError):
    """The command may have run. Read back the state before taking further action."""
