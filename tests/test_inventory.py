"""Synthetic cloud responses for device and project metadata."""

from typing import Any

import pytest

from tplink_smbcloud.errors import ProtocolError
from tplink_smbcloud.inventory import (
    check_update,
    get_capabilities,
    get_device_details,
    get_device_overview,
    get_project_details,
    get_regions,
)


def test_details_use_nms_names_and_exclude_raw_metadata() -> None:
    def post(path: str, data: dict[str, Any]) -> object:
        assert path == "/tums/deviceManager/v2/getNmsDeviceDetails"
        assert data == {"devId": "d", "projectId": "p"}
        return {
            **data,
            "deviceStatus": 5,
            "deviceType": "SWITCH",
            "deviceName": "Example",
            "groupId": 9007199254740993,
            "groupName": "Demo group",
            "ip": "192.0.2.2",
            "ethernet": "02:00:00:00:00:01",
            "firmVersion": "2",
            "hardVersion": "1",
            "supportRemoteManagement": False,
            "managerAuthType": "excluded",
            "token": "excluded",
        }

    details = get_device_details(post, "p", "d")
    assert details["online"] is None
    assert details["group_id"] == "9007199254740993"
    assert details["group_name"] == "Demo group"
    assert details["mac"] == "02:00:00:00:00:01"
    assert details["firmware_version"] == "2"
    assert details["hardware_version"] == "1"
    assert details["supports_remote_management"] is False
    assert "excluded" not in repr(details)


@pytest.mark.parametrize(
    "data",
    [
        {"existFirmware": False, "firmwareInfo": None},
        {"existFirmware": True, "firmwareInfo": {"firmwareVer": "4", "downloadUrl": "excluded"}},
        {"existFirmware": True, "firmwareInfo": {"unknown": "excluded"}},
    ],
)
def test_firmware_check_does_not_expose_downloads(data: dict[str, Any]) -> None:
    def post(path: str, params: dict[str, Any]) -> object:
        assert path == "/tums/deviceManager/v1/getDeviceUpgradeFirmwareInfo"
        assert params == {"deviceIndex": "d", "projectId": "p"}
        return data

    expected = (data["firmwareInfo"] or {}).get("firmwareVer")
    assert check_update(post, "p", "d") == {"available": data["existFirmware"], "version": expected}


def test_capability_support_preserves_device_strings() -> None:
    def post(path: str, params: dict[str, Any]) -> object:
        assert path == "/tums/deviceManager/v2/getCapability"
        assert params == {
            "devId": "d",
            "projectId": "p",
            "moduleList": ["port", "lag", "network", "new_module_spec", "vlan", "fdb_manage"],
        }
        return {
            "port": {"poe_capability": {"support": "0", "version": "1", "token": "excluded"}},
            "new_module_spec": {"app_version": "1", "new_module_list": ["vlan"]},
            "token": "excluded",
        }

    result = get_capabilities(post, "p", "d")
    assert result["port"]["poe_capability"] == {"support": "0", "version": "1"}
    assert result["new_module_spec"]["new_module_list"] == ["vlan"]
    assert "excluded" not in repr(result)


@pytest.mark.parametrize(
    ("function", "response"),
    [
        (get_device_details, {"devId": "other", "projectId": "p"}),
        (get_device_details, {"devId": "d", "projectId": "other"}),
        (get_device_details, {"deviceName": "Missing IDs"}),
        (check_update, {"existFirmware": "false"}),
        (check_update, {"existFirmware": True, "deviceIndex": "other"}),
        (get_capabilities, {"port": {"poe_capability": {"support": {"token": "excluded"}}}}),
        (get_capabilities, {"port": "excluded"}),
        (get_capabilities, {}),
    ],
)
def test_malformed_results_never_become_a_success(function: Any, response: object) -> None:
    with pytest.raises(ProtocolError):
        function(lambda *_: response, "p", "d")


def test_project_overview_uses_confirmed_owner_and_per_type_counts() -> None:
    def post(path: str, body: dict[str, Any]) -> object:
        if path.endswith("/getEnterpriseList"):
            return [{"enterpriseId": "e", "enterpriseName": "Demo"}]
        if path.endswith("/getAllProjectInfo"):
            return {"total": 1, "list": [{"projectId": "p", "projectName": "Project"}]}
        assert path == "/tums/deviceManager/v1/getDeviceOverview"
        assert body == {
            "enterpriseId": "e",
            "projectId": "p",
            "resTypeList": ["devMainType"],
            "filterAnd": {},
        }
        counts = {"totalNum": 4, "offlineNum": 2, "abnormalNum": 1}
        return {**counts, "deviceOverview": [{**counts, "type": "SWITCH"}]}

    result = get_device_overview(post, "p")
    assert result["offline_count"] == 2
    assert result["by_type"] == [
        {"device_type": "SWITCH", "total_count": 4, "offline_count": 2, "abnormal_count": 1}
    ]


def test_project_counts_can_be_unknown() -> None:
    def post(path: str, params: dict[str, Any]) -> object:
        assert path == "/tums/resource/v2/getProjectDetails"
        assert params == {"projectId": "p", "needDevNum": 1, "needPlaceNum": 0}
        return {"projectId": "p", "projectName": "Example", "deviceNum": 12, "onlineNum": None}

    result = get_project_details(post, "p")
    assert result["device_count"] == 12
    assert result["online_count"] is None


def test_root_regions_paginate_and_preserve_ids() -> None:
    def post(path: str, params: dict[str, Any]) -> object:
        assert path == "/tums/resource/v2/getPagedRootRegions"
        assert params["projectId"] == "p"
        assert params["authType"] == ["deviceManager:0"]
        assert params["needDevNum"] == 1
        assert params["needPlaceNum"] == 1
        assert params["sort"] == [{"placeType": "asc"}, {"order": "asc"}]
        return {
            "total": 2,
            "list": [
                {
                    "projectId": "p",
                    "regionName": "Example",
                    "regionId": params["start"],
                    "hasChildren": 1,
                    "totalDevNum": 4,
                    "totalDevOnlineNum": 3,
                }
            ],
        }

    result = get_regions(post, "p")
    assert [r["region_id"] for r in result] == ["0", "1"]
    assert result[0]["device_count"] == 4
    assert result[0]["online_count"] == 3


def test_project_boundaries_are_checked() -> None:
    row = {"projectId": "other", "projectName": "Demo", "regionId": "r", "regionName": "Example"}
    with pytest.raises(ProtocolError):
        get_project_details(lambda *_: row, "p")
    with pytest.raises(ProtocolError):
        get_regions(lambda *_: {"list": [row], "total": 1}, "p")
    with pytest.raises(ProtocolError):
        get_device_overview(lambda *_: row, "p", "e")
