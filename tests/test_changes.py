"""Public SDK configuration plans, metadata readback and CLI integration."""

from __future__ import annotations

import json
from dataclasses import FrozenInstanceError
from typing import Any

import httpx
import pytest

from tplink_smbcloud import (
    ChangePlan,
    SMBCloud,
    WriteOutcomeUnknown,
    cli,
    plan_change,
)


def forbidden(request: httpx.Request) -> httpx.Response:
    pytest.fail("Unexpected network request")


@pytest.mark.parametrize(
    ("action", "kwargs"),
    [
        ("set-poe", {"port_id": True, "enabled": True}),
        ("set-poe", {"port_id": 1, "enabled": 1}),
        ("set-poe", {"port_id": 1, "enabled": "off"}),
        ("set-port-enabled", {"port_id": 1, "name": "Demo"}),
        ("set-port-comment", {"port_id": 1, "enabled": False, "comment": "Demo"}),
        ("clear-rate-limit", {"port_id": 1, "ingress_mbps": 0}),
        ("set-rate-limit", {"port_id": 1}),
        ("rename-device", {"name": "Demo", "port_id": 1}),
        ("rename-device", {"comment": "Demo"}),
        ("unknown", {}),
    ],
)
def test_invalid_or_ambiguous_plan(action: str, kwargs: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        plan_change("p", "d", action, **kwargs)


@pytest.mark.parametrize(
    "value",
    [True, -0.001, float("inf"), float("nan"), 1.0001, "1e3", "0.0001", "10000.001", " ", "4_0"],
)
def test_invalid_rate_fails_before_login(value: Any) -> None:
    with SMBCloud("u", "p", transport=httpx.MockTransport(forbidden)) as cloud:
        with pytest.raises(ValueError):
            cloud.switch("p", "d").set_rate_limit(1, ingress_mbps=value)


def test_preview_immutable_and_bound_to_target() -> None:
    plan = plan_change("p", "d", "set-rate-limit", port_id=1, ingress_mbps="1.001")
    with pytest.raises(FrozenInstanceError):
        plan.port_id = 2  # type: ignore[misc]
    plan.to_dict()["changes"].clear()
    assert plan.changes == {"ingress_limit_mbps": 1.001}
    with SMBCloud("u", "p", transport=httpx.MockTransport(forbidden)) as cloud:
        for project, device in [("p", "x"), ("x", "d")]:
            with pytest.raises(ValueError):
                cloud.switch(project, device).apply(plan)
        with pytest.raises(ValueError):
            cloud.switch("p", "d")._set_port(1, {"pvid": "5"})
        with pytest.raises(ValueError):
            cloud.switch("p", "d")._set_port(1, {})


class CloudMock:
    """The write succeeds once. Only the following read can prove the new state."""

    def __init__(self, *, error: str = "") -> None:
        self.error = error
        self.name = "Switch"
        self.comment = "Camera"
        self.writes: list[dict[str, Any]] = []
        self.calls: list[str] = []

    def client(self) -> SMBCloud:
        return SMBCloud("u", "p", transport=httpx.MockTransport(self))

    def __call__(self, request: httpx.Request) -> httpx.Response:
        endpoint = request.url.path
        self.calls.append(endpoint.rsplit("/", 1)[1])
        body = json.loads(request.content)
        if endpoint == "/tums/account/v1/login":
            return httpx.Response(
                200, json={"error_code": 0}, headers={"Set-Cookie": "SESSIONID=fake; Path=/"}
            )
        if self.writes and self.error == "readback":
            return httpx.Response(200, json={"error_code": -321})
        result: Any = None
        if endpoint == "/tums/devConfig/v1/passthroughWithTimeout":
            assert body["param"]["method"] == "get" and body["param"]["port"]["table"] == "pl"
            result = {
                "responseData": {
                    "error_code": 0,
                    "port": {"pl": [{"pl_1": "1;1;0;300;0;0;0;449153"}], "count": {"pl": 1}},
                }
            }
        elif endpoint == "/tums/deviceManager/v2/getNmsDeviceDetails":
            assert body == {"projectId": "p", "devId": "d"}
            result = {
                **body,
                "deviceType": "SMARTSWITCH",
                "deviceName": self.name,
                "location": "Office",
                "managerAuthType": 1,
                "stackInfo": None,
                "groupId": "wrong" if self.writes and self.error == "drift" else "004",
            }
        elif endpoint == "/tums/devConfig/v2/getPortInfoList":
            assert body == {"projectId": "p", "deviceIndex": "d", "portIdList": ["1"]}
            result = [
                {
                    "portId": "1",
                    "portComment": self.comment,
                    "connectedDeviceType": {
                        "customType": 1,
                        "connectedDeviceTypeId": "wrong"
                        if self.writes and self.error == "drift"
                        else "002",
                    },
                }
            ]
        else:
            assert not self.writes
            self.writes.append(body)
            if self.error == "timeout":
                raise httpx.ReadTimeout("Lost response")
            if endpoint == "/tums/deviceManager/v1/setDeviceInfo":
                assert body == {
                    "siteId": "p",
                    "deviceIndex": "d",
                    "deviceName": "实验室",
                    "deviceAddr": "Office",
                    "deviceGroup": "004",
                }
                self.name = body["deviceName"]
            else:
                assert endpoint == "/tums/devConfig/v1/batchSetPortInfo"
                assert body == {
                    "projectId": "p",
                    "deviceIndex": "d",
                    "portIdList": ["1"],
                    "portComment": body["portComment"],
                    "connectedDeviceType": "002",
                }
                self.comment = body["portComment"]
            if self.error == "conflict":
                return httpx.Response(200, json={"error_code": 0, "success": False})
            return httpx.Response(200, json={"error_code": 0})
        if self.writes and self.error == "inner":
            target = result[0] if isinstance(result, list) else result
            target["success"] = False
        return httpx.Response(200, json={"error_code": 0, "result": result})


@pytest.mark.parametrize("comment", ["", "教室 100% / AP"])
def test_comment_preserves_type_and_skips_repeated_write(comment: str) -> None:
    mock = CloudMock()
    with mock.client() as cloud:
        switch = cloud.switch("p", "d")
        result = switch.set_port_comment(1, comment)
        assert result.changed and result.verified
        assert result.before == {"comment": "Camera"} and result.after == {"comment": comment}
        assert mock.calls[-2:] == ["batchSetPortInfo", "getPortInfoList"]
        assert not switch.set_port_comment(1, comment).changed
        assert len(mock.writes) == 1


def test_rename_preserves_location_and_group() -> None:
    mock = CloudMock()
    with mock.client() as cloud:
        plan = ChangePlan("p", "d", "rename-device", name="实验室")
        result = cloud.switch("p", "d").apply(plan)
        assert result.before == {"name": "Switch"} and result.after == plan.changes
        assert result.port_id is None and result.changed and result.verified
        assert not cloud.rename_device("p", "d", "实验室").changed
        assert len(mock.writes) == 1


@pytest.mark.parametrize("error", ["drift", "timeout", "readback", "conflict", "inner"])
@pytest.mark.parametrize("rename", [True, False])
def test_metadata_outcome_unknown_disallows_replay(error: str, rename: bool) -> None:
    mock = CloudMock(error=error)
    with mock.client() as cloud, pytest.raises(WriteOutcomeUnknown) as exc:
        if rename:
            cloud.rename_device("p", "d", "实验室")
        else:
            cloud.switch("p", "d").set_port_comment(1, "AP")
    assert len(mock.writes) == 1
    if error == "readback":
        assert exc.value.code == -321


@pytest.mark.parametrize("error", ["", "drift"])
def test_cli_executes_only_explicit_change(
    error: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    mock = CloudMock(error=error)
    monkeypatch.setattr(SMBCloud, "from_env", mock.client)
    args = ["rename-device", "--project-id", "p", "--device-id", "d", "--name", "实验室"]
    assert cli.main(args) == 0
    assert json.loads(capsys.readouterr().out)["data"]["execute"] is False
    assert mock.calls == []
    status = cli.main([*args, "--execute"])
    output = capsys.readouterr()
    assert len(mock.writes) == 1
    if error:
        assert status == 5 and not output.out
        assert json.loads(output.err)["error"]["type"] == "WriteOutcomeUnknown"
    else:
        assert status == 0 and not output.err
        data = json.loads(output.out)["data"]
        assert data["execute"] and data["verified"] and data["changed"]
        assert data["after"] == {"name": "实验室"}
