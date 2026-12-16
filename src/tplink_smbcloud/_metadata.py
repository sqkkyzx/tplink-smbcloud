"""Single-target cloud metadata edits. Never send a switch configuration command."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from ._session import WebSession
from ._validation import require_id
from .errors import DeviceError, ProtocolError, WriteOutcomeUnknown
from .inventory import validate_target

_SMART = {"SMARTSWITCH", "SMB.PONONU-SMARTSWITCH", "SMB.PONONU.SMARTSWITCH"}
_EMOJI = re.compile(
    r"[\U00010000-\U0010ffff\u2600-\u27bf\u203c\u2049\u20e3\u24c2\u25aa-\u25ab"
    r"\u25b6\u25c0\u25fb-\u25fe\u3030\u303d\u3297\u3299\ufe0f]"
)


@dataclass(frozen=True)
class NameState:
    name: str
    device_type: str
    location: str | None
    group_id: str | int | None


@dataclass(frozen=True)
class CommentState:
    comment: str
    connected_device_type: str | int
    custom_type: bool = False


def _check_text(value: str) -> None:
    if not isinstance(value, str) or not value.isprintable() or _EMOJI.search(value):
        raise ValueError("Expected plain text without control characters or emoji")


def validate_name(name: str, device_type: str | None = None) -> str:
    """Apply the generic length limit offline and the device-specific rule after lookup."""
    _check_text(name)
    if not name or name != name.strip():
        raise ValueError("Device name cannot be empty or have surrounding whitespace")
    kind = (device_type or "").upper()
    strict = kind in _SMART or kind in {"SMBFIBERCONVERTER", "POWER"}
    limit, weight = (32, 3) if strict or "CPE" in kind else (40, 2)
    if sum(1 if ord(c) <= 128 else weight for c in name) > limit:
        raise ValueError("Device name exceeds the weighted length limit")
    if strict and not re.fullmatch(r"[A-Za-z0-9 _\u4e00-\u9fa5-]+", name):
        raise ValueError("Unsupported characters in device name for this device type")
    if ("SWITCH" in kind or kind in {"SMB.PONOLT", "SMB.PONONU"}) and not re.fullmatch(
        r"[A-Za-z0-9 _@:/.\u4e00-\u9fa5-]+", name
    ):
        raise ValueError("Unsupported characters in switch name")
    return name


def validate_comment(comment: str) -> str:
    """An empty string clears a comment. Preserve intentional spaces in other text."""
    _check_text(comment)
    if len(comment) > 32 or (comment and not comment.strip()):
        raise ValueError("Use up to 32 characters or an empty string to clear the comment")
    return comment


def _matches(value: object, expected: str | int) -> bool:
    return type(value) in (str, int) and str(value) == str(expected)


def _target(
    row: dict[str, Any], project_id: str, device_id: str, port_id: int | None = None
) -> None:
    validate_target(row, project_id, device_id)
    if row.get("success", True) is not True:
        raise ProtocolError("Metadata returned a conflicting success flag")
    for key in ("error_code", "code"):
        if key in row and (type(row[key]) is not int or row[key] != 0):
            raise ProtocolError("Metadata returned a conflicting error code")
    if "siteId" in row and not _matches(row["siteId"], project_id):
        raise ProtocolError("Metadata returned for another site")
    if port_id is not None:
        if "portId" in row and not _matches(row["portId"], port_id):
            raise ProtocolError("Metadata returned for another port")
        if "portIdList" in row and not _one_port(row["portIdList"], port_id):
            raise ProtocolError("Metadata returned for a different port selection")


def _port(port_id: int) -> str:
    if type(port_id) is not int or port_id <= 0:
        raise ValueError("port_id must be a positive integer")
    return str(port_id)


def _one_port(value: object, port_id: int) -> bool:
    return isinstance(value, list) and len(value) == 1 and _matches(value[0], port_id)


def read_name(session: WebSession, project_id: str, device_id: str) -> NameState:
    params = {
        "projectId": require_id(project_id, "project_id"),
        "devId": require_id(device_id, "device_id"),
    }
    row = session.read("/tums/deviceManager/v2/getNmsDeviceDetails", params)
    if not isinstance(row, dict) or not params.keys() <= row.keys():
        raise ProtocolError("Missing project or device in metadata")
    _target(row, project_id, device_id)
    permission = row.get("managerAuthType")
    if type(permission) is not int or permission != 1:
        raise DeviceError("Device control permission is not confirmed")
    stack = row.get("stackInfo")
    if stack is not None and (not isinstance(stack, dict) or stack.get("role") != "master"):
        raise DeviceError("Cannot rename a stack member without a confirmed master role")
    name, kind = row.get("deviceName"), row.get("deviceType")
    if not isinstance(name, str) or not name.strip():
        raise ProtocolError("Missing device name")
    if not isinstance(kind, str) or not kind or any(c.isspace() for c in kind):
        raise ProtocolError("Missing device name or type")
    # Null and missing are different. Both fields are submitted with the new name.
    if "location" not in row or "groupId" not in row:
        raise ProtocolError("Cannot preserve device location and group")
    location, group = row["location"], row["groupId"]
    if location is not None and not isinstance(location, str):
        raise ProtocolError("Invalid device location")
    if group is not None and (type(group) not in (str, int) or not str(group).strip()):
        raise ProtocolError("Invalid device group")
    return NameState(name, kind, location, group)


def _connected_type(value: object) -> tuple[str | int, bool]:
    if value is None:
        return "", False
    if not isinstance(value, dict):
        raise ProtocolError("Invalid connected device type")
    custom = value.get("customType", 0)
    if type(custom) not in (bool, int) or custom not in (0, 1):
        raise ProtocolError("Unknown connected device type flag")
    if "customType" not in value and value.get("connectedDeviceTypeId") not in (None, ""):
        raise ProtocolError("Cannot distinguish built-in and custom device type")
    # The console submits a custom ID or the built-in type's name, never its label.
    if custom:
        code = value.get("connectedDeviceTypeId")
        if not isinstance(code, (str, int)) or isinstance(code, bool) or not str(code).strip():
            raise ProtocolError("Missing custom device type identifier")
        return code, True
    name = value.get("connectedDeviceName")
    if not isinstance(name, str):
        raise ProtocolError("Missing connected device type name")
    return name, False


def read_comment(
    session: WebSession, project_id: str, device_id: str, port_id: int
) -> CommentState:
    params = {
        "projectId": require_id(project_id, "project_id"),
        "deviceIndex": require_id(device_id, "device_id"),
        "portIdList": [_port(port_id)],
    }
    rows = session.read("/tums/devConfig/v2/getPortInfoList", params)
    if isinstance(rows, dict):
        _target(rows, project_id, device_id, port_id)
        if "total" in rows and not _matches(rows["total"], 1):
            raise ProtocolError("Expected one port metadata row")
        rows = rows.get("list")
    if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
        raise ProtocolError("Expected one port metadata row")
    row = rows[0]
    _target(row, project_id, device_id, port_id)
    if "portId" not in row:
        raise ProtocolError("Missing port ID")
    if "portComment" not in row or "connectedDeviceType" not in row:
        raise ProtocolError("Incomplete port metadata")
    comment = row["portComment"]
    if comment is not None and not isinstance(comment, str):
        raise ProtocolError("Invalid port comment")
    return CommentState(comment or "", *_connected_type(row["connectedDeviceType"]))


def _matches_receipt(key: str, value: object, request: dict[str, Any]) -> bool:
    if key in ("projectId", "siteId"):
        return _matches(value, request.get("projectId") or request["siteId"])
    if key in ("devId", "deviceIndex"):
        return _matches(value, request["deviceIndex"])
    if key in ("portId", "portIdList") and "portIdList" in request:
        port_id = int(request["portIdList"][0])
        return _one_port(value, port_id) if key == "portIdList" else _matches(value, port_id)
    if key in ("code", "error_code"):
        return type(value) is int and value == 0
    if key == "success":
        return value is True
    return key in request and type(value) is type(request[key]) and value == request[key]


def _acknowledge(result: object, request: dict[str, Any]) -> None:
    """The console accepts an empty result. Reject conflicting or unfamiliar receipts."""
    if result is None:
        return
    if not isinstance(result, dict) or not all(
        _matches_receipt(key, value, request) for key, value in result.items()
    ):
        raise WriteOutcomeUnknown("Unconfirmed metadata write. Read the target before retrying")


def write_name(
    session: WebSession, project_id: str, device_id: str, current: NameState, name: str
) -> None:
    request = {
        "siteId": require_id(project_id, "project_id"),
        "deviceIndex": require_id(device_id, "device_id"),
        "deviceName": validate_name(name, current.device_type),
        "deviceAddr": current.location,
        "deviceGroup": current.group_id,
    }
    _acknowledge(session.write("/tums/deviceManager/v1/setDeviceInfo", request), request)


def write_comment(
    session: WebSession,
    project_id: str,
    device_id: str,
    port_id: int,
    current: CommentState,
    comment: str,
) -> None:
    request = {
        "projectId": require_id(project_id, "project_id"),
        "deviceIndex": require_id(device_id, "device_id"),
        "portIdList": [_port(port_id)],
        "portComment": validate_comment(comment),
        "connectedDeviceType": current.connected_device_type,
    }
    _acknowledge(session.write("/tums/devConfig/v1/batchSetPortInfo", request), request)
