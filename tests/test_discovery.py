"""Synthetic web-console responses. Never contact a real account in tests."""

from typing import Any

import pytest

from tplink_smbcloud.discovery import (
    Device,
    Project,
    find_devices,
    get_all_devices,
    get_device_status,
    get_devices,
    get_enterprises,
    get_projects,
)
from tplink_smbcloud.errors import ProtocolError

ENTERPRISES = "/tums/resource/v2/getEnterpriseList"
PROJECTS = "/tums/resource/v3/getAllProjectInfo"
DEVICES = "/tums/deviceManager/v2/getDeviceList"
STATUS = "/tums/deviceManager/v1/getDeviceLocation"
DEVICE_ID = "9007199254740993001"
STATUS_FIELDS = {"deviceName": "Test switch", "deviceType": "SMARTSWITCH"}


@pytest.mark.parametrize(("code", "online"), [(1, True), (0, False), (2, None), (91, None)])
def test_status_requires_only_device_index(code: int, online: bool | None) -> None:
    def post(path: str, data: dict[str, Any]) -> object:
        assert path == STATUS
        assert data == {"deviceIndex": DEVICE_ID}
        return {**STATUS_FIELDS, "deviceStatus": code}

    device = get_device_status(post, DEVICE_ID)
    assert device.device_id == DEVICE_ID
    assert device.device_status == code
    assert device.is_online() is online
    assert device.online is online
    assert device.project_id is None


def test_optional_time_placeholders_allow_legacy_status_and_project_queries() -> None:
    row = {
        **STATUS_FIELDS,
        "deviceStatus": 1,
        "continuousOnlineTime": "0",
        "continuousOfflineTime": "",
    }
    device = get_device_status(lambda *_: row, DEVICE_ID)
    assert (device.online, device.continuous_online_time, device.continuous_offline_time) == (
        True,
        0,
        None,
    )
    project = {"projectId": "P", "projectName": "Demo", "runningTime": "123", "offlineNum": ""}
    projects = get_projects(lambda *_: {"total": 1, "list": [project]}, "E")
    assert projects[0].running_time == 123 and projects[0].offline_count is None


@pytest.mark.parametrize("bad_code", [None, True, "1", 1.0])
def test_malformed_status_is_not_offline(bad_code: object) -> None:
    with pytest.raises(ProtocolError):
        get_device_status(lambda *_: {**STATUS_FIELDS, "deviceStatus": bad_code}, DEVICE_ID)


def test_wrong_device_is_rejected() -> None:
    result = {**STATUS_FIELDS, "deviceStatus": 1, "deviceIndex": "different"}
    with pytest.raises(ProtocolError):
        get_device_status(lambda *_: result, DEVICE_ID)


def test_discover_owner_and_read_all_pages_with_server_side_limit() -> None:
    calls: list[tuple[str, int]] = []

    def post(path: str, data: dict[str, Any]) -> object:
        calls.append((path, data.get("start", 0)))
        if path == ENTERPRISES:
            assert data == {}
            return [
                {"enterpriseId": "e1", "enterpriseName": "One"},
                {"enterpriseId": "e2", "enterpriseName": "Two"},
            ]
        if path == PROJECTS:
            if data["filterAnd"]["enterpriseId"] == "e1":
                return {"total": 0, "list": []}
            return {"total": 1, "list": [{"projectId": "p", "projectName": "Lab"}]}
        assert path == DEVICES
        assert data["filterAnd"] == {"enterpriseId": "e2", "projectId": "p", "needDevSort": 1}
        assert data["filterOr"] == {}
        assert data["limit"] > 1
        row = {
            **STATUS_FIELDS,
            "deviceIndex": int(DEVICE_ID) + data["start"],
            "deviceStatus": 1,
            "deviceModel": "Test model",
            "projectId": "p",
        }
        return {"total": 2, "list": [row]}

    devices = get_devices(post, "p")
    assert devices[0] == Device(DEVICE_ID, "Test switch", "SMARTSWITCH", 1, "p", "Test model")
    assert devices[1].device_id == str(int(DEVICE_ID) + 1)
    assert calls == [(ENTERPRISES, 0), (PROJECTS, 0), (PROJECTS, 0), (DEVICES, 0), (DEVICES, 1)]


def test_explicit_owner_avoids_extra_discovery_and_paginates_projects() -> None:
    def post(path: str, data: dict[str, Any]) -> object:
        assert path == PROJECTS
        assert data["filterAnd"] == {"enterpriseId": "owner"}
        return {"total": 2, "list": [{"projectId": f"p{data['start']}", "projectName": "Lab"}]}

    assert get_projects(post, "owner") == [
        Project("p0", "Lab", "owner"),
        Project("p1", "Lab", "owner"),
    ]


def test_missing_or_ambiguous_owner_is_not_guessed() -> None:
    def post(path: str, data: dict[str, Any]) -> object:
        if path == ENTERPRISES:
            return [{"enterpriseId": k, "enterpriseName": k} for k in ("a", "b")]
        assert path == PROJECTS
        return {"total": 1, "list": [{"projectId": "shared", "projectName": "Office"}]}

    for project in ("shared", "absent"):
        with pytest.raises(ValueError):
            get_devices(post, project)


@pytest.mark.parametrize(
    "response",
    [
        {"total": 2, "list": []},
        {"total": 0, "list": [{}]},
        {"total": 1, "list": [None]},
        {"total": 2, "list": [{"projectId": "repeated", "projectName": "A"}]},
        {"total": 1, "list": [{"projectId": "a", "projectName": "A", "enterpriseId": "b"}]},
        {"list": []},
        [],
    ],
)
def test_invalid_pages_fail_instead_of_looping_or_silently_truncating(response: object) -> None:
    count = 0

    def post(path: str, data: dict[str, Any]) -> object:
        nonlocal count
        count += 1
        assert count <= 2
        return response

    with pytest.raises(ProtocolError):
        get_projects(post, "e")


def test_wrong_project_fails_instead_of_mixing_devices() -> None:
    row = {**STATUS_FIELDS, "deviceIndex": "d", "deviceStatus": 1, "projectId": "other"}
    with pytest.raises(ProtocolError):
        get_devices(lambda *_: {"total": 1, "list": [row]}, "expected", "e")


def test_enterprises_reject_wrong_result_shape() -> None:
    with pytest.raises(ProtocolError):
        get_enterprises(lambda *_: {"list": []})


def _inventory(path: str, body: dict[str, Any]) -> object:
    assert body["filterAnd"]["enterpriseId"] == "e"
    if path == PROJECTS:
        return {
            "total": 2,
            "list": [
                {
                    "projectId": "p",
                    "projectName": "Lab",
                    "deviceNum": 2,
                    "offlineNum": 1,
                    "createTime": "2025-01-01",
                    "runningTime": 3,
                },
                {"projectId": "q", "projectName": "Other"},
            ],
        }
    assert path == DEVICES
    if body["filterAnd"]["projectId"] == "q":
        return {
            "total": 1,
            "list": [
                {**STATUS_FIELDS, "projectId": "q", "deviceIndex": "c", "deviceStatus": 9},
            ],
        }
    return {
        "total": 2,
        "list": [
            {
                **STATUS_FIELDS,
                "projectId": "p",
                "deviceIndex": "001",
                "deviceStatus": 0,
                "ip": "192.0.2.10",
                "mac": "02-00-00-00-AB-CD",
                "regionId": 43,
                "regionName": "Building",
                "parentId": "a",
                "parentDeviceName": "Controller",
                "location": "",
                "locationName": "Cabinet",
                "firmwareVer": "1",
                "newFirmwareVer": "2",
                "hardwareVer": "3",
                "continuousOnlineTime": 0,
                "continuousOfflineTime": 123,
                "qrCode": "excluded",
                "extend": {"token": "excluded"},
            },
            {
                **STATUS_FIELDS,
                "projectId": "p",
                "deviceIndex": "b",
                "deviceStatus": 1,
                "ip": "2001:db8::1",
            },
        ],
    }


def test_all_projects_preserve_metadata_without_raw_private_fields() -> None:
    project = get_projects(_inventory, "e")[0]
    assert (project.created_at, project.running_time) == ("2025-01-01", 3)
    assert (project.device_count, project.offline_count) == (2, 1)
    devices = get_all_devices(_inventory, "e")
    assert [d.device_id for d in devices] == ["001", "b", "c"]
    device = devices[0]
    assert (device.region_id, device.region_name) == ("43", "Building")
    assert (device.parent_id, device.parent_name) == ("a", "Controller")
    assert (device.location, device.location_name) == (None, "Cabinet")
    assert (device.firmware_version, device.new_firmware_version, device.hardware_version) == (
        "1",
        "2",
        "3",
    )
    assert (device.continuous_online_time, device.continuous_offline_time) == (0, 123)
    assert "excluded" not in repr(devices)


@pytest.mark.parametrize(
    ("filters", "expected"),
    [
        ({"online": False}, ["001"]),
        ({"online": True}, ["b"]),
        (
            {"name": "SWIt", "device_id": "001", "ip": "192.0.2.10", "mac": "02:00:00:00:ab:cd"},
            ["001"],
        ),
        ({"mac": "0200.0000.abcd"}, ["001"]),
        ({"device_id": "1"}, []),
        ({"name": "Switch", "ip": "192.0.2.1"}, []),
        ({"device_id": "001", "online": True}, []),
        ({"project_id": "p", "ip": "2001:0db8:0:0::1"}, ["b"]),
    ],
)
def test_find_devices_matches_all_filters(filters: dict[str, Any], expected: list[str]) -> None:
    found = find_devices(_inventory, enterprise_id="e", **filters)
    assert [device.device_id for device in found] == expected


@pytest.mark.parametrize(
    "filters",
    [
        {"online": 0},
        {"mac": "02:00"},
        {"ip": "192.0"},
        {"name": " "},
        {"device_id": 123},
    ],
)
def test_invalid_filters_fail_before_discovery(filters: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        find_devices(lambda *_: pytest.fail("unexpected call"), **filters)
