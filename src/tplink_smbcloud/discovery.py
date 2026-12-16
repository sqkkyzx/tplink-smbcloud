"""Read-only discovery through the domestic SMBCloud web console."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from ipaddress import ip_address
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
    device_count: int | None = None
    offline_count: int | None = None
    created_at: str | None = None
    running_time: int | None = None
    project_type: str | None = None
    place_type: str | None = None


@dataclass(frozen=True)
class Device:
    """Cloud snapshot. Continuous time fields are raw values from the console."""

    device_id: str
    name: str
    device_type: str
    device_status: int
    project_id: str | None = None
    model: str | None = None
    ip: str | None = None
    mac: str | None = None
    firmware_version: str | None = None
    hardware_version: str | None = None
    new_firmware_version: str | None = None
    location: str | None = None
    location_name: str | None = None
    project_name: str | None = None
    region_id: str | None = None
    region_name: str | None = None
    group_id: str | None = None
    group_name: str | None = None
    parent_id: str | None = None
    parent_name: str | None = None
    continuous_online_time: int | None = None
    continuous_offline_time: int | None = None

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


def _optional_text(row: dict[str, Any], key: str) -> str | None:
    value = row.get(key)
    if value is None or isinstance(value, str) and not value.strip():
        return None
    return _text(row, key)


def _optional_id(row: dict[str, Any], key: str) -> str | None:
    return None if row.get(key) in (None, "") else _identifier(row, key)


def _integer(row: dict[str, Any], key: str) -> int:
    value = row.get(key)
    if type(value) is not int:
        raise ProtocolError(f"Missing or invalid {key} in the discovery response")
    return value


def _optional_int(row: dict[str, Any], key: str) -> int | None:
    value = row.get(key)
    if value is None or value == "":
        return None
    if isinstance(value, str) and value.isascii() and value.isdecimal() and len(value) <= 20:
        return int(value)
    return _integer(row, key)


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
                Project(
                    _identifier(row, "projectId"),
                    _text(row, "projectName"),
                    owner,
                    device_count=_optional_int(row, "deviceNum"),
                    offline_count=_optional_int(row, "offlineNum"),
                    created_at=_optional_text(row, "createTime"),
                    running_time=_optional_int(row, "runningTime"),
                    project_type=_optional_text(row, "projectType"),
                    place_type=_optional_text(row, "placeTypeName"),
                )
            )
    return projects


def _device(row: dict[str, Any], device_id: str) -> Device:
    if any(key in row and _identifier(row, key) != device_id for key in ("deviceIndex", "devId")):
        raise ProtocolError("Device response contained a different identifier")
    return Device(
        device_id=device_id,
        name=_text(row, "deviceName"),
        device_type=_text(row, "deviceType"),
        device_status=_integer(row, "deviceStatus"),
        project_id=_optional_id(row, "projectId"),
        model=_optional_text(row, "deviceModel"),
        ip=_optional_text(row, "ip"),
        mac=_optional_text(row, "mac") or _optional_text(row, "ethernet"),
        firmware_version=_optional_text(row, "firmwareVer") or _optional_text(row, "firmVersion"),
        hardware_version=_optional_text(row, "hardwareVer") or _optional_text(row, "hardVersion"),
        new_firmware_version=_optional_text(row, "newFirmwareVer"),
        location=_optional_text(row, "location"),
        location_name=_optional_text(row, "locationName"),
        project_name=_optional_text(row, "projectName"),
        region_id=_optional_id(row, "regionId"),
        region_name=_optional_text(row, "regionName"),
        group_id=_optional_id(row, "groupId"),
        group_name=_optional_text(row, "groupName"),
        parent_id=_optional_id(row, "parentId"),
        parent_name=_optional_text(row, "parentDeviceName"),
        continuous_online_time=_optional_int(row, "continuousOnlineTime"),
        continuous_offline_time=_optional_int(row, "continuousOfflineTime"),
    )


def _owner(post: _Post, project_id: str, enterprise_id: str | None) -> str:
    require_id(project_id, "project_id")
    if enterprise_id is not None:
        return require_id(enterprise_id, "enterprise_id")
    owners = {p.enterprise_id for p in get_projects(post) if p.project_id == project_id}
    if len(owners) != 1:
        raise ValueError("Cannot resolve the project to one visible enterprise")
    return owners.pop()


def get_devices(post: _Post, project_id: str, enterprise_id: str | None = None) -> list[Device]:
    """Read every page of a project's devices. Resolve its owner if omitted."""
    enterprise_id = _owner(post, project_id, enterprise_id)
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


def get_all_devices(post: _Post, enterprise_id: str | None = None) -> list[Device]:
    """List devices across visible projects, preserving each project's IDs."""
    return [
        device
        for project in get_projects(post, enterprise_id)
        for device in get_devices(post, project.project_id, project.enterprise_id)
    ]


def _mac_key(value: str) -> str:
    return re.sub(r"[-:.]", "", value).lower()


def _ip_key(value: str) -> str | None:
    try:
        return str(ip_address(value))
    except ValueError:
        return None


def find_devices(
    post: _Post,
    *,
    project_id: str | None = None,
    enterprise_id: str | None = None,
    name: str | None = None,
    ip: str | None = None,
    mac: str | None = None,
    device_id: str | None = None,
    online: bool | None = None,
) -> list[Device]:
    """Apply all filters locally. Only names allow case-insensitive substring matches."""
    if device_id is not None:
        require_id(device_id, "device_id")
    if online is not None and type(online) is not bool:
        raise ValueError("online must be True, False or None")
    if name is not None and (not isinstance(name, str) or not name.strip()):
        raise ValueError("name must be a non-empty string")
    if ip is not None:
        ip = _ip_key(require_id(ip, "ip"))
        if ip is None:
            raise ValueError("ip must be an IPv4 or IPv6 address")
    if mac is not None:
        mac = _mac_key(require_id(mac, "mac"))
        if not re.fullmatch("[0-9a-f]{12}", mac):
            raise ValueError("mac must be a complete MAC address")
    devices = (
        get_all_devices(post, enterprise_id)
        if project_id is None
        else get_devices(post, project_id, enterprise_id)
    )
    return [
        d
        for d in devices
        if (device_id is None or d.device_id == device_id)
        and (online is None or d.online is online)
        and (name is None or name.casefold() in d.name.casefold())
        and (ip is None or _ip_key(d.ip or "") == ip)
        and (mac is None or _mac_key(d.mac or "") == mac)
    ]
