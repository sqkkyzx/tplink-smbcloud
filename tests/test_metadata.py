"""Synthetic metadata reads, writes and contradictory acknowledgements."""

from typing import Any
from unittest.mock import Mock

import pytest

from tplink_smbcloud._metadata import (
    CommentState,
    NameState,
    read_comment,
    read_name,
    validate_comment,
    validate_name,
    write_comment,
    write_name,
)
from tplink_smbcloud._session import WebSession
from tplink_smbcloud.errors import CloudError, DeviceError, ProtocolError, WriteOutcomeUnknown

DEVICE = {
    "projectId": "p",
    "devId": "001",
    "deviceName": "Original",
    "deviceType": "SMARTSWITCH",
    "managerAuthType": 1,
    "location": " East wing ",
    "groupId": "0002",
    "stackInfo": None,
}
PORT = {
    "portId": "12",
    "portComment": "Original",
    "connectedDeviceType": {"customType": 0, "connectedDeviceName": "WIRELESS_AP"},
}


@pytest.fixture
def session() -> Mock:
    client = Mock(spec_set=WebSession)
    client.write.return_value = None
    return client


@pytest.mark.parametrize(
    "bad", [None, 0, True, " ", "\n", "A\rB", "A\x00", "\udfff", "A😀", "✈️", "A\u200b"]
)
def test_plain_text_only(bad: Any) -> None:
    with pytest.raises(ValueError):
        validate_name(bad)
    with pytest.raises(ValueError):
        validate_comment(bad)


def test_boundaries_and_device_rules() -> None:
    assert validate_name("测" * 20) == "测" * 20
    assert validate_name("测" * 10 + "_1", "SMARTSWITCH") == "测" * 10 + "_1"
    assert validate_name("A:B @./_1", "SWITCH") == "A:B @./_1"
    assert validate_comment("测" * 32) == "测" * 32
    assert validate_comment(" 100% @办公室 ") == " 100% @办公室 "
    assert validate_comment("") == ""
    with pytest.raises(ValueError):
        validate_comment("A" * 33)


@pytest.mark.parametrize(
    ("name", "kind"),
    [
        ("", None),
        (" A", None),
        ("A ", None),
        ("测" * 21, None),
        ("A" * 41, None),
        ("测" * 11, "SMARTSWITCH"),
        ("测" * 11, "CPE"),
        ("A:B", "POWER"),
        ("a/b", "SMB.PONONU-SMARTSWITCH"),
        ("a/b", "SMB.PONONU.SMARTSWITCH"),
        ("A.B", "SMBFIBERCONVERTER"),
        ("A#B", "SWITCH"),
        ("A#B", "SMB.PONONU"),
    ],
)
def test_invalid_names(name: str, kind: str | None) -> None:
    with pytest.raises(ValueError):
        validate_name(name, kind)


@pytest.mark.parametrize(("location", "group"), [(" East wing ", "0002"), ("", 0), (None, None)])
def test_rename_preserves_fields_and_raw_types(
    session: Mock, location: str | None, group: str | int | None
) -> None:
    session.read.return_value = {**DEVICE, "location": location, "groupId": group}
    before = read_name(session, "p", "001")
    assert before == NameState("Original", "SMARTSWITCH", location, group)
    session.read.assert_called_once_with(
        "/tums/deviceManager/v2/getNmsDeviceDetails", {"projectId": "p", "devId": "001"}
    )
    write_name(session, "p", "001", before, "楼层_3")
    session.write.assert_called_once_with(
        "/tums/deviceManager/v1/setDeviceInfo",
        {
            "siteId": "p",
            "deviceIndex": "001",
            "deviceName": "楼层_3",
            "deviceAddr": location,
            "deviceGroup": group,
        },
    )


@pytest.mark.parametrize(
    "key",
    ["projectId", "devId", "deviceName", "deviceType", "managerAuthType", "location", "groupId"],
)
def test_missing_name_metadata(session: Mock, key: str) -> None:
    row = dict(DEVICE)
    del row[key]
    session.read.return_value = row
    with pytest.raises((ProtocolError, DeviceError)):
        read_name(session, "p", "001")
    session.write.assert_not_called()


@pytest.mark.parametrize(
    "bad",
    [
        {"projectId": "other"},
        {"siteId": "other"},
        {"devId": 1},
        {"deviceIndex": "different"},
        {"deviceName": None},
        {"deviceType": " "},
        {"location": []},
        {"groupId": False},
    ],
)
def test_bad_name_metadata(session: Mock, bad: dict[str, Any]) -> None:
    session.read.return_value = {**DEVICE, **bad}
    with pytest.raises(ProtocolError):
        read_name(session, "p", "001")
    session.write.assert_not_called()


@pytest.mark.parametrize(
    "bad",
    [
        {"managerAuthType": True},
        {"managerAuthType": 0},
        {"managerAuthType": 2},
        {"managerAuthType": "1"},
        {"stackInfo": {"role": "slave"}},
        {"stackInfo": {}},
    ],
)
def test_only_authorized_targets(session: Mock, bad: dict[str, Any]) -> None:
    session.read.return_value = {**DEVICE, **bad}
    with pytest.raises(DeviceError):
        read_name(session, "p", "001")
    session.write.assert_not_called()


def test_name_model_rechecked_at_write(session: Mock) -> None:
    session.read.return_value = {**DEVICE, "stackInfo": {"role": "master"}}
    current = read_name(session, "p", "001")
    name = validate_name("Allowed.Offline")
    with pytest.raises(ValueError):
        write_name(session, "p", "001", current, name)
    session.write.assert_not_called()


@pytest.mark.parametrize(
    ("connected", "expected"),
    [
        (None, CommentState("", "")),
        ({"customType": 0, "connectedDeviceName": ""}, CommentState("", "")),
        ({"customType": 0, "connectedDeviceName": "IPC"}, CommentState("", "IPC")),
        (
            {"customType": 1, "connectedDeviceTypeId": 5, "connectedDeviceName": "Label"},
            CommentState("", 5, True),
        ),
        ({"customType": True, "connectedDeviceTypeId": "009"}, CommentState("", "009", True)),
    ],
)
def test_single_port_preserves_device_type(
    session: Mock, connected: object, expected: CommentState
) -> None:
    session.read.return_value = [{**PORT, "portComment": None, "connectedDeviceType": connected}]
    before = read_comment(session, "p", "001", 12)
    assert before == expected
    query = {"projectId": "p", "deviceIndex": "001", "portIdList": ["12"]}
    session.read.assert_called_once_with("/tums/devConfig/v2/getPortInfoList", query)
    write_comment(session, "p", "001", 12, before, "测试 100%")
    session.write.assert_called_once_with(
        "/tums/devConfig/v1/batchSetPortInfo",
        {
            **query,
            "portComment": "测试 100%",
            "connectedDeviceType": expected.connected_device_type,
        },
    )


def test_clear_one_comment_with_matching_receipt(session: Mock) -> None:
    session.read.return_value = {"list": [PORT], "total": 1, "deviceIndex": "001"}
    before = read_comment(session, "p", "001", 12)
    assert before == CommentState("Original", "WIRELESS_AP")
    assert before != CommentState("Original", "WIRELESS_AP", True)
    session.write.return_value = {
        "projectId": "p",
        "deviceIndex": "001",
        "portIdList": [12],
        "portId": "12",
        "success": True,
        "portComment": "",
    }
    write_comment(session, "p", "001", 12, before, "")
    session.write.assert_called_once()
    assert session.write.call_args.args[1]["portComment"] == ""


@pytest.mark.parametrize(
    "response",
    [
        None,
        [],
        [PORT, PORT],
        [{"portId": 12}],
        [{"portId": 12, "portComment": ""}],
        [{"portId": 12, "connectedDeviceType": None}],
        [{**PORT, "portId": "13"}],
        [{**PORT, "portId": True}],
        [{**PORT, "portComment": 0}],
        [{**PORT, "connectedDeviceType": {}}],
        [
            {
                **PORT,
                "connectedDeviceType": {"connectedDeviceTypeId": "9", "connectedDeviceName": "AP"},
            }
        ],
        [{**PORT, "connectedDeviceType": {"customType": 1}}],
        [{**PORT, "connectedDeviceType": {"customType": 1, "connectedDeviceTypeId": True}}],
        [{**PORT, "connectedDeviceType": {"customType": 3, "connectedDeviceName": "other"}}],
        [{**PORT, "devId": "another"}],
        [{**PORT, "portIdList": [12, 13]}],
        {"list": [PORT], "total": 2},
        {"list": [PORT], "projectId": "another"},
    ],
)
def test_invalid_port_metadata(session: Mock, response: object) -> None:
    session.read.return_value = response
    with pytest.raises(ProtocolError):
        read_comment(session, "p", "001", 12)
    session.write.assert_not_called()


@pytest.mark.parametrize("bad", [True, 0, "12", -1])
def test_port_id_checked_before_any_call(session: Mock, bad: Any) -> None:
    with pytest.raises(ValueError):
        read_comment(session, "p", "001", bad)
    with pytest.raises(ValueError):
        write_comment(session, "p", "001", bad, CommentState("", ""), "New")
    session.read.assert_not_called()
    session.write.assert_not_called()


@pytest.mark.parametrize(
    "receipt",
    [
        False,
        0,
        [],
        {"error_code": 1},
        {"code": False},
        {"success": False},
        {"siteId": "other"},
        {"deviceIndex": "1"},
        {"devId": "other"},
        {"unexpected": "excluded"},
    ],
)
def test_untrusted_write_receipts(session: Mock, receipt: object) -> None:
    session.write.return_value = receipt
    with pytest.raises(WriteOutcomeUnknown):
        write_name(session, "p", "001", NameState("Original", "SWITCH", None, None), "New")
    session.write.assert_called_once()


@pytest.mark.parametrize(
    "receipt",
    [
        {"portId": "13"},
        {"portIdList": [12, 13]},
        {"portComment": "other"},
        {"connectedDeviceType": "other"},
    ],
)
def test_mismatched_port_receipts(session: Mock, receipt: object) -> None:
    session.write.return_value = receipt
    with pytest.raises(WriteOutcomeUnknown):
        write_comment(session, "p", "001", 12, CommentState("", ""), "New")
    session.write.assert_called_once()


def test_no_retries_on_cloud_failure(session: Mock) -> None:
    session.write.side_effect = CloudError("Rejected")
    with pytest.raises(CloudError):
        write_comment(session, "p", "001", 12, CommentState("", ""), "New")
    session.write.assert_called_once()


def test_invalid_comment_never_written(session: Mock) -> None:
    with pytest.raises(ValueError):
        write_comment(session, "p", "001", 12, CommentState("", ""), "A\nB")
    session.write.assert_not_called()


@pytest.mark.parametrize("extra", [{"success": False}, {"code": False}, {"error_code": -1}])
def test_failed_metadata_cannot_pass_preflight(session: Mock, extra: dict[str, object]) -> None:
    session.read.return_value = {**DEVICE, **extra}
    with pytest.raises(ProtocolError):
        read_name(session, "p", "001")
    for page in ([{**PORT, **extra}], {"list": [PORT], **extra}):
        session.read.return_value = page
        with pytest.raises(ProtocolError):
            read_comment(session, "p", "001", 12)
    session.write.assert_not_called()


@pytest.mark.parametrize(
    "missing",
    [
        {"portId": "12", "portComment": "Demo", "connectedDeviceType": "AP"},
        {"connectedDeviceType": None, "portComment": ""},
    ],
)
def test_unreadable_or_unidentified_port(session: Mock, missing: dict[str, object]) -> None:
    session.read.return_value = [missing]
    with pytest.raises(ProtocolError):
        read_comment(session, "p", "001", 12)
    session.write.assert_not_called()
