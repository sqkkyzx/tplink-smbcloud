"""Read-only discovery through the domestic SMBCloud web console."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any

from ._validation import require_id
from .errors import ProtocolError

_Post = Callable[[str, dict[str, Any]], object]
_ENTERPRISES = "/tums/resource/v2/getEnterpriseList"
_PROJECTS = "/tums/resource/v3/getAllProjectInfo"
_DEVICES = "/tums/deviceManager/v2/getDeviceList"
_LOCATION = "/tums/deviceManager/v1/getDeviceLocation"


@dataclass(frozen=True)
class Enterprise:
    enterprise_id: str
    name: str


@dataclass(frozen=True)
class Project:
    project_id: str
    name: str
    enterprise_id: str


@dataclass(frozen=True)
class Device:
    """Cloud inventory entry. A status-only lookup may omit the project and model."""

    device_id: str
    name: str
    device_type: str
    device_status: int
    project_id: str | None = None
    model: str | None = None

    @property
    def online(self) -> bool | None:
        """True if online, False if offline, None for transitional or unknown states."""
        return {1: True, 0: False}.get(self.device_status)

    def is_online(self) -> bool | None:
        """Return the status of this snapshot without sending another request."""
        return self.online


def _object(value: object) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ProtocolError("Expected an object in the discovery response")
    return value


def _text(row: dict[str, Any], key: str) -> str:
    value = row.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ProtocolError(f"Missing or invalid {key} in the discovery response")
    return value


def _identifier(row: dict[str, Any], key: str) -> str:
    value = row.get(key)
    if type(value) is int:
        value = str(value)
    if not isinstance(value, str) or not value or any(c.isspace() for c in value):
        raise ProtocolError(f"Missing or invalid {key} in the discovery response")
    return value


def _pages(
    post: _Post, path: str, filters: dict[str, Any], id_field: str
) -> Iterator[dict[str, Any]]:
    # The server may cap pages below the requested limit. Advance by actual rows.
    start = 0
    total: int | None = None
    seen: set[str] = set()
    while total is None or start < total:
        page = _object(post(path, {**filters, "start": start, "limit": 50}))
        count = page.get("total")
        rows = page.get("list")
        if type(count) is not int or count < 0 or not isinstance(rows, list):
            raise ProtocolError("Invalid discovery pagination metadata")
        if total is not None and count != total:
            raise ProtocolError("Inventory changed during pagination; refresh the list")
        total = count
        if start + len(rows) > total or (not rows and start < total):
            raise ProtocolError("Incomplete or inconsistent discovery page")
        for entry in rows:
            row = _object(entry)
            identifier = _identifier(row, id_field)
            if identifier in seen:
                raise ProtocolError(f"Repeated {id_field} during pagination")
            seen.add(identifier)
            yield row
        start += len(rows)


def get_enterprises(post: _Post) -> list[Enterprise]:
    """Return the enterprises available to the signed-in account."""
    rows = post(_ENTERPRISES, {})
    if not isinstance(rows, list):
        raise ProtocolError("Expected an enterprise list")
    return [
        Enterprise(_identifier(row, "enterpriseId"), _text(row, "enterpriseName"))
        for row in map(_object, rows)
    ]


def get_projects(post: _Post, enterprise_id: str | None = None) -> list[Project]:
    """List projects for one enterprise or across all visible enterprises."""
    owners = (
        [e.enterprise_id for e in get_enterprises(post)]
        if enterprise_id is None
        else [require_id(enterprise_id, "enterprise_id")]
    )
    projects = []
    for owner in owners:
        filters = {
            "filterAnd": {"enterpriseId": owner},
            "sort": [{"topTime": "desc"}, {"createTime": "desc"}],
        }
        for row in _pages(post, _PROJECTS, filters, "projectId"):
            if "enterpriseId" in row and _identifier(row, "enterpriseId") != owner:
                raise ProtocolError("Project returned for a different enterprise")
            projects.append(
                Project(_identifier(row, "projectId"), _text(row, "projectName"), owner)
            )
    return projects


def _device(row: dict[str, Any], device_id: str) -> Device:
    status = row.get("deviceStatus")
    if type(status) is not int:
        raise ProtocolError("Missing or invalid deviceStatus")
    if any(key in row and _identifier(row, key) != device_id for key in ("deviceIndex", "devId")):
        raise ProtocolError("Device response contained a different identifier")
    return Device(
        device_id=device_id,
        name=_text(row, "deviceName"),
        device_type=_text(row, "deviceType"),
        device_status=status,
        project_id=_identifier(row, "projectId") if row.get("projectId") is not None else None,
        model=_text(row, "deviceModel") if row.get("deviceModel") else None,
    )


def get_devices(post: _Post, project_id: str, enterprise_id: str | None = None) -> list[Device]:
    """Read every page of a project's devices. Resolve its owner if omitted."""
    require_id(project_id, "project_id")
    if enterprise_id is None:
        owners = {p.enterprise_id for p in get_projects(post) if p.project_id == project_id}
        if len(owners) != 1:
            raise ValueError("Cannot resolve the project to one visible enterprise")
        enterprise_id = owners.pop()
    require_id(enterprise_id, "enterprise_id")
    filters = {
        "filterAnd": {
            "needDevSort": 1,
            "projectId": project_id,
            "enterpriseId": enterprise_id,
        },
        "filterOr": {},
    }
    devices = []
    for row in _pages(post, _DEVICES, filters, "deviceIndex"):
        if _identifier(row, "projectId") != project_id or (
            "enterpriseId" in row and _identifier(row, "enterpriseId") != enterprise_id
        ):
            raise ProtocolError("Device returned outside the requested project or enterprise")
        devices.append(_device(row, _identifier(row, "deviceIndex")))
    return devices


def get_device_status(post: _Post, device_id: str) -> Device:
    """Query the cloud's view of one device with no inventory lookup."""
    require_id(device_id, "device_id")
    return _device(_object(post(_LOCATION, {"deviceIndex": device_id})), device_id)
