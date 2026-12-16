"""Read-only cloud metadata. Return selected fields without raw response bodies."""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from ._validation import require_id
from .discovery import (
    _device,
    _identifier,
    _integer,
    _object,
    _optional_id,
    _optional_int,
    _optional_text,
    _owner,
    _pages,
    _Post,
    _text,
)
from .errors import ProtocolError

_MODULES = ("port", "lag", "network", "new_module_spec", "vlan", "fdb_manage")


def _target(
    post: _Post, path: str, project_id: str, device_id: str, **extra: Any
) -> dict[str, Any]:
    key = "deviceIndex" if path.endswith("/getDeviceUpgradeFirmwareInfo") else "devId"
    request = {
        "projectId": require_id(project_id, "project_id"),
        key: require_id(device_id, "device_id"),
        **extra,
    }
    result = _object(post(path, request))
    validate_target(result, project_id, device_id)
    return result


def validate_target(result: dict[str, Any], project_id: str, device_id: str) -> None:
    """Reject mismatched identifiers when the console echoes a request target."""
    for field, expected in (
        ("projectId", project_id),
        ("devId", device_id),
        ("deviceIndex", device_id),
    ):
        if field in result and _identifier(result, field) != expected:
            raise ProtocolError("Cloud returned data for another project or device")


def _flag(row: dict[str, Any], key: str) -> bool:
    value = row.get(key)
    if type(value) is not bool:
        raise ProtocolError(f"Invalid {key} flag in the cloud response")
    return value


def get_device_details(post: _Post, project_id: str, device_id: str) -> dict[str, Any]:
    """Fetch NMS details, including group membership and management features."""
    row = _target(post, "/tums/deviceManager/v2/getNmsDeviceDetails", project_id, device_id)
    if "devId" not in row or "projectId" not in row:
        raise ProtocolError("Missing device or project identifier in NMS details")
    device = _device(row, device_id)
    features = {
        "supportCapability": "supports_capabilities",
        "supportRemoteManagement": "supports_remote_management",
        "supportLocalUpgrade": "supports_local_upgrade",
        "supportBatchConfig": "supports_batch_config",
        "supportConfigTwoWaySync": "supports_config_sync",
        "supportExportConfig": "supports_export_config",
        "supportImportConfig": "supports_import_config",
        "supportSaveCfg": "supports_save_config",
    }
    return {
        **asdict(device),
        "online": device.online,
        **{name: _flag(row, key) for key, name in features.items() if row.get(key) is not None},
    }


def check_update(post: _Post, project_id: str, device_id: str) -> dict[str, Any]:
    """Check firmware availability. Exclude download URLs and any signed metadata."""
    row = _target(
        post, "/tums/deviceManager/v1/getDeviceUpgradeFirmwareInfo", project_id, device_id
    )
    available = _flag(row, "existFirmware")
    version = None
    if available and isinstance(row.get("firmwareInfo"), dict):
        info = row["firmwareInfo"]
        version = _optional_text(info, "firmwareVer") or _optional_text(info, "version")
    return {"available": available, "version": version}


def get_capabilities(post: _Post, project_id: str, device_id: str) -> dict[str, Any]:
    """Read switch module capabilities, retaining the console's raw support strings."""
    result = _target(
        post,
        "/tums/deviceManager/v2/getCapability",
        project_id,
        device_id,
        moduleList=list(_MODULES),
    )
    modules: dict[str, Any] = {}
    for name in _MODULES:
        if name not in result:
            continue
        data = _object(result[name])
        if name == "new_module_spec":
            names = data.get("new_module_list", [])
            if not isinstance(names, list) or not all(isinstance(x, str) for x in names):
                raise ProtocolError("Invalid module name list")
            modules[name] = {
                "app_version": _optional_text(data, "app_version"),
                "new_module_list": names,
            }
            continue
        module: dict[str, Any] = {}
        for key, value in data.items():
            if key != "module_version" and not key.endswith("_capability"):
                continue
            entry = _object(value)
            selected = {
                field: _text(entry, field) for field in ("support", "version") if field in entry
            }
            if selected:
                module[key] = selected
        if module:
            modules[name] = module
    if not modules:
        raise ProtocolError("Missing device capability data")
    return modules


def _counts(row: dict[str, Any]) -> dict[str, int]:
    counts = {
        "total_count": _integer(row, "totalNum"),
        "offline_count": _integer(row, "offlineNum"),
        "abnormal_count": _integer(row, "abnormalNum"),
    }
    if min(counts.values()) < 0:
        raise ProtocolError("Invalid device counts")
    return counts


def get_device_overview(
    post: _Post, project_id: str, enterprise_id: str | None = None
) -> dict[str, Any]:
    """Read cloud totals and individual device-type counts for one project."""
    owner = _owner(post, project_id, enterprise_id)
    result = _object(
        post(
            "/tums/deviceManager/v1/getDeviceOverview",
            {
                "enterpriseId": owner,
                "projectId": project_id,
                "resTypeList": ["devMainType"],
                "filterAnd": {},
            },
        )
    )
    for key, expected in (("enterpriseId", owner), ("projectId", project_id)):
        if key in result and _identifier(result, key) != expected:
            raise ProtocolError("Device overview returned for another project or enterprise")
    rows = result.get("deviceOverview")
    if not isinstance(rows, list):
        raise ProtocolError("Missing device overview")
    by_type = [{"device_type": _text(row, "type"), **_counts(row)} for row in map(_object, rows)]
    return {"project_id": project_id, "enterprise_id": owner, **_counts(result), "by_type": by_type}


def get_project_details(post: _Post, project_id: str) -> dict[str, Any]:
    """Fetch project metadata. A missing count stays unknown."""
    params = {
        "projectId": require_id(project_id, "project_id"),
        "needDevNum": 1,
        "needPlaceNum": 0,
    }
    row = _object(post("/tums/resource/v2/getProjectDetails", params))
    if _identifier(row, "projectId") != project_id:
        raise ProtocolError("Details returned for another project")
    return {
        "project_id": project_id,
        "name": _text(row, "projectName"),
        "project_type": _optional_text(row, "projectType"),
        "place_type": _optional_text(row, "placeTypeName"),
        "created_at": _optional_text(row, "createTime"),
        "device_count": _optional_int(row, "deviceNum"),
        "online_count": _optional_int(row, "onlineNum"),
    }


def get_regions(post: _Post, project_id: str) -> list[dict[str, Any]]:
    """List root regions only, including the server's count of online devices."""
    params = {
        "projectId": require_id(project_id, "project_id"),
        "needDevNum": 1,
        "needPlaceNum": 1,
        "hidePlaceType": 0,
        "authType": ["deviceManager:0"],
        "sort": [{"placeType": "asc"}, {"order": "asc"}],
    }
    regions = []
    for row in _pages(post, "/tums/resource/v2/getPagedRootRegions", params, "regionId"):
        if _identifier(row, "projectId") != project_id:
            raise ProtocolError("Region returned for another project")
        regions.append(
            {
                "project_id": project_id,
                "region_id": _identifier(row, "regionId"),
                "name": _text(row, "regionName"),
                "parent_id": _optional_id(row, "parentId"),
                "level": _optional_int(row, "regionLevel"),
                "has_children": _optional_int(row, "hasChildren"),
                "place_count": _optional_int(row, "placeNum"),
                "device_count": _optional_int(row, "totalDevNum"),
                "online_count": _optional_int(row, "totalDevOnlineNum"),
            }
        )
    return regions
