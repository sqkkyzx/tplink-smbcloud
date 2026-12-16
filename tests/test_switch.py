"""Exercise the complete switch flow against synthetic HTTP responses."""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import quote

import httpx
import pytest

from tplink_smbcloud import (
    AuthenticationError,
    CloudError,
    DeviceError,
    ProtocolError,
    SMBCloud,
    WriteOutcomeUnknown,
    plan_repower,
)

LOGIN = "/tums/account/v1/login"
PASSTHROUGH = "/tums/devConfig/v1/passthroughWithTimeout"


def reply(device: dict[str, Any]) -> httpx.Response:
    return httpx.Response(200, json={"error_code": 0, "result": {"responseData": device}})


def page(total: int, *ids: int, poe: int = 3) -> httpx.Response:
    """The server can leave empty slots for every port outside this page."""
    status = (1 << 18) | (2 << 16) | (poe << 14)
    rows = [
        {f"pl_{i}": quote(f"{i};1;0;154;36;0;0;{status}") if i in ids else ""}
        for i in range(1, total + 1)
    ]
    return reply({"error_code": 0, "port": {"pl": rows, "count": {"pl": total}}})


class Console:
    """Serve expected responses in order. Any extra read or write fails the test."""

    def __init__(self, *responses: httpx.Response | httpx.TimeoutException) -> None:
        self.responses = list(responses)
        self.calls: list[dict[str, Any]] = []
        self.logins = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        if request.url.path == LOGIN:
            self.logins += 1
            assert self.logins == 1
            return httpx.Response(
                200, json={"error_code": 0}, headers={"Set-Cookie": "SESSIONID=fake; Path=/"}
            )
        assert request.url.path == PASSTHROUGH
        assert request.headers["type"] == "web"
        assert "SESSIONID=fake" in request.headers["cookie"]
        body = json.loads(request.content)
        param = body.pop("param")
        assert body == {"projectId": "p", "devId": "d", "timeout": 10000}
        self.calls.append(param)
        if param["method"] == "get":
            bounds = param["port"]["para"]
            assert param == {"method": "get", "port": {"table": "pl", "para": bounds}}
            assert 0 < bounds["end"] - bounds["start"] <= 10
        assert self.responses, "Unexpected additional request"
        response = self.responses.pop(0)
        if isinstance(response, httpx.TimeoutException):
            raise response
        return response

    @property
    def offsets(self) -> list[int]:
        return [p["port"]["para"]["start"] for p in self.calls if p["method"] == "get"]


def test_pagination_advances_by_populated_rows() -> None:
    handler = Console(page(13, *range(1, 11)), page(13, 11), page(13, 12, 13))
    with SMBCloud("u", "p", transport=httpx.MockTransport(handler)) as cloud:
        ports = cloud.switch("p", "d").get_ports()
    assert [p.port_id for p in ports] == list(range(1, 14))
    assert handler.offsets == [0, 10, 11]


def test_port_lookup_uses_physical_id() -> None:
    handler = Console(page(2, 1), page(2, 2))
    with SMBCloud("u", "p", transport=httpx.MockTransport(handler)) as cloud:
        port = cloud.switch("p", "d").get_poe_status(2)
    assert (port.port_id, port.poe_state, port.power_w) == (2, "on", 3.6)


def test_missing_port_is_an_error() -> None:
    handler = Console(page(1, 1))
    with SMBCloud("u", "p", transport=httpx.MockTransport(handler)) as cloud:
        with pytest.raises(DeviceError):
            cloud.switch("p", "d").get_poe_status(2)


def test_ambiguous_preflight_prevents_write() -> None:
    content = page(1, 1).content.replace(b'"pl_1":', b'"pl_1":"hidden","pl_1":')
    handler = Console(httpx.Response(200, content=content))
    with SMBCloud("u", "p", transport=httpx.MockTransport(handler)) as cloud:
        with pytest.raises(ProtocolError):
            cloud.switch("p", "d").repower(1)
    assert handler.offsets == [0]


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("code", -1),
        ("code", False),
        ("code", "0"),
        ("inner_code", -1),
        ("devId", "other"),
        ("projectId", "other"),
        ("deviceIndex", "other"),
        ("devId", None),
    ],
)
def test_conflicts_stop_preflight_and_cannot_confirm_a_write(field: str, value: object) -> None:
    body = page(1, 1).json()
    if field == "code":
        body["code"] = value
    elif field == "inner_code":
        body["result"]["responseData"]["code"] = value
    else:
        body["result"][field] = value
    ambiguous = httpx.Response(200, json=body)
    before = Console(ambiguous)
    with SMBCloud("u", "p", transport=httpx.MockTransport(before)) as cloud:
        with pytest.raises(ProtocolError):
            cloud.switch("p", "d").repower(1)
    assert [p["method"] for p in before.calls] == ["get"]
    after = Console(page(1, 1), httpx.Response(200, json=ambiguous.json()))
    with SMBCloud("u", "p", transport=httpx.MockTransport(after)) as cloud:
        with pytest.raises(WriteOutcomeUnknown):
            cloud.switch("p", "d").repower(1)
    assert [p["method"] for p in after.calls] == ["get", "do"]


@pytest.mark.parametrize("nested", [True, False])
def test_ambiguous_acknowledgement_never_confirms_a_write(nested: bool) -> None:
    duplicate = '{"error_code":-1,"error_code":0}'
    if nested:
        response = httpx.Response(
            200, json={"error_code": 0, "result": {"responseData": duplicate}}
        )
    else:
        response = httpx.Response(
            200, text=duplicate[:-1] + ',"result":{"responseData":{"error_code":0}}}'
        )
    handler = Console(page(1, 1), response)
    with SMBCloud("u", "p", transport=httpx.MockTransport(handler)) as cloud:
        with pytest.raises(WriteOutcomeUnknown):
            cloud.switch("p", "d").repower(1)
    assert [p["method"] for p in handler.calls] == ["get", "do"]


@pytest.mark.parametrize(
    "second",
    [page(2), page(2, 1), page(2, 1, 2), page(3, 2), reply({"error_code": 0})],
    ids=["empty", "repeated", "overlapping", "changed-count", "missing-table"],
)
def test_inconsistent_pagination_prevents_writes(second: httpx.Response) -> None:
    handler = Console(page(2, 1), second)
    with SMBCloud("u", "p", transport=httpx.MockTransport(handler)) as cloud:
        with pytest.raises(ProtocolError):
            cloud.switch("p", "d").repower(1)
    assert handler.offsets == [0, 1]


@pytest.mark.parametrize(
    "second",
    [page(2, 2, poe=0), page(2, 2, poe=1), page(2, 2, poe=2)],
    ids=["unsupported", "unknown", "off"],
)
def test_preflight_rejects_entire_batch_if_one_port_is_ineligible(second: httpx.Response) -> None:
    handler = Console(page(2, 1), second)
    with SMBCloud("u", "p", transport=httpx.MockTransport(handler)) as cloud:
        with pytest.raises(DeviceError):
            cloud.switch("p", "d").repower([1, 2])
    assert handler.offsets == [0, 1]


def test_preflight_rejects_missing_port_without_partial_write() -> None:
    handler = Console(page(1, 1))
    with SMBCloud("u", "p", transport=httpx.MockTransport(handler)) as cloud:
        with pytest.raises(DeviceError):
            cloud.switch("p", "d").repower([1, 2])
    assert handler.offsets == [0]


@pytest.mark.parametrize("selection", [0, True, [1, -1], [], "1-2"])
def test_invalid_selection_fails_before_login(selection: Any) -> None:
    handler = Console()
    with SMBCloud("u", "p", transport=httpx.MockTransport(handler)) as cloud:
        with pytest.raises(ValueError):
            cloud.switch("p", "d").repower(selection)
    assert handler.logins == 0
    assert not handler.calls


def test_plan_does_not_use_http(monkeypatch: pytest.MonkeyPatch) -> None:
    def unexpected_http(*args: Any, **kwargs: Any) -> None:
        pytest.fail("Planning must not call the cloud")

    monkeypatch.setattr(httpx.Client, "send", unexpected_http)
    plan = plan_repower("p", "d", [4, 2, 1, 4])
    assert (plan.project_id, plan.device_id, plan.ports) == ("p", "d", (1, 2, 4))


@pytest.mark.parametrize(
    ("selection", "expected", "encoded"),
    [(1, (1,), "1"), ([4, 1, 2, 4], (1, 2, 4), "1-2%2C4")],
)
def test_repower_reads_all_pages_then_writes_once(
    selection: int | list[int], expected: tuple[int, ...], encoded: str
) -> None:
    handler = Console(page(4, 1, 2), page(4, 3, 4), reply({"error_code": 0}))
    with SMBCloud("u", "p", transport=httpx.MockTransport(handler)) as cloud:
        switch = cloud.switch("p", "d")
        result = switch.repower(selection if isinstance(selection, int) else iter(selection))
    assert result.accepted is True
    assert result.ports == expected
    assert handler.offsets == [0, 2]
    assert [p["method"] for p in handler.calls] == ["get", "get", "do"]
    assert handler.calls[-1] == {"method": "do", "port": {"port_poe_reload": {"id": encoded}}}


def test_explicit_device_rejection_preserves_code() -> None:
    handler = Console(page(1, 1), reply({"error_code": -57629}))
    with SMBCloud("u", "p", transport=httpx.MockTransport(handler)) as cloud:
        with pytest.raises(DeviceError) as error:
            cloud.switch("p", "d").repower(1)
    assert error.value.code == -57629
    assert [p["method"] for p in handler.calls] == ["get", "do"]


@pytest.mark.parametrize(
    ("code", "error_type"), [(-82402, AuthenticationError), (-123, CloudError)]
)
def test_cloud_failure_overrides_inner_success_without_retry(
    code: int, error_type: type[AuthenticationError] | type[CloudError]
) -> None:
    rejected = {"error_code": code, "result": {"responseData": {"error_code": 0}}}
    handler = Console(page(1, 1), httpx.Response(200, json=rejected))
    with SMBCloud("u", "p", transport=httpx.MockTransport(handler)) as cloud:
        with pytest.raises(error_type) as error:
            cloud.switch("p", "d").repower(1)
    assert error.value.code == code
    assert [p["method"] for p in handler.calls] == ["get", "do"]
    assert handler.logins == 1


@pytest.mark.parametrize(
    "failure",
    [
        httpx.ReadTimeout("No response"),
        httpx.Response(502, text="Bad gateway"),
        httpx.Response(200, text="Invalid JSON"),
        httpx.Response(200, json={"error_code": 0}),
        reply({}),
        reply({"error_code": False}),
        reply({"error_code": "0"}),
    ],
    ids=["timeout", "gateway", "invalid-json", "missing-device", "missing-code", "bool", "str"],
)
def test_ambiguous_write_is_never_replayed(
    failure: httpx.Response | httpx.TimeoutException,
) -> None:
    handler = Console(page(1, 1), failure)
    with SMBCloud("u", "p", transport=httpx.MockTransport(handler)) as cloud:
        with pytest.raises(WriteOutcomeUnknown):
            cloud.switch("p", "d").repower(1)
    assert [p["method"] for p in handler.calls] == ["get", "do"]
