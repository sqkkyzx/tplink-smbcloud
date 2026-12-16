"""Exercise the public client against a scripted, entirely local HTTP transport."""

from __future__ import annotations

import json

import httpx
import pytest

from tplink_smbcloud import (
    AuthenticationError,
    CloudError,
    ProtocolError,
    RequestError,
    SMBCloud,
    SMBCloudError,
    VerificationRequired,
)

ORIGIN = "https://smbcloud.tp-link.com.cn"
LOGIN = "/tums/account/v1/login"
READ = "/tums/resource/v2/getEnterpriseList"


class Script(httpx.MockTransport):
    """Fail on any extra request, including an unexpected login or retry."""

    def __init__(self, *steps: httpx.Response | httpx.TransportError) -> None:
        self.requests: list[httpx.Request] = []
        self.steps = list(steps)
        super().__init__(self.reply)

    def reply(self, request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert str(request.url) in (ORIGIN + LOGIN, ORIGIN + READ)
        self.requests.append(request)
        assert self.steps, "Unexpected HTTP request"
        step = self.steps.pop(0)
        if isinstance(step, httpx.TransportError):
            raise step
        return step

    @property
    def paths(self) -> list[str]:
        return [request.url.path for request in self.requests]


def login(cookie: str = "SESSIONID=mock") -> httpx.Response:
    return httpx.Response(
        200,
        json={"error_code": 0},
        headers=[
            ("Set-Cookie", f"{cookie}; Path=/; Secure; HttpOnly"),
            ("Set-Cookie", "XSRF-TOKEN=mock%2Btoken%3D; Path=/; Secure"),
        ],
    )


def inventory() -> httpx.Response:
    return httpx.Response(200, json={"code": 0, "result": []})


def reject(code: int) -> httpx.Response:
    return httpx.Response(200, json={"error_code": code, "message": "private-response-field"})


@pytest.mark.parametrize("name", ["SESSIONID", "CLOUDSESSIONID"])
def test_lazy_login_cookie_reuse_and_close(name: str) -> None:
    transport = Script(login(f"{name}=mock"), inventory(), inventory())
    with SMBCloud("u", "p", transport=transport) as cloud:
        assert transport.paths == []
        assert cloud.get_enterprises() == []
        assert cloud.get_enterprises() == []
    assert transport.paths == [LOGIN, READ, READ]
    auth, first, second = transport.requests
    payload = json.loads(auth.content)
    assert payload == {"username": "u", "password": "p", "terminalUUID": payload["terminalUUID"]}
    assert isinstance(payload["terminalUUID"], str) and payload["terminalUUID"]
    assert auth.headers["referer"] == ORIGIN + "/login.html"
    assert "cookie" not in auth.headers
    for request in transport.requests:
        assert request.headers["origin"] == ORIGIN
        assert request.headers["type"] == "web"
        assert request.headers["content-type"].startswith("application/json")
    for request in (first, second):
        assert request.headers["referer"] == ORIGIN + "/index.html"
        assert f"{name}=mock" in request.headers["cookie"]
        assert request.headers["x-xsrf-token"] == "mock+token="
        assert json.loads(request.content) == {}
    cloud.close()
    with pytest.raises(RequestError):
        cloud.get_enterprises()


def test_explicit_login_without_xsrf_cookie() -> None:
    auth = httpx.Response(
        200, json={"error_code": 0}, headers={"set-cookie": "SESSIONID=test; Path=/"}
    )
    transport = Script(auth, inventory())
    with SMBCloud("u", "p", transport=transport) as cloud:
        cloud.login()
        assert transport.paths == [LOGIN]
        assert cloud.get_enterprises() == []
    assert transport.paths == [LOGIN, READ]
    assert "x-xsrf-token" not in transport.requests[1].headers


def test_conflicting_xsrf_cookies_stop_before_request() -> None:
    auth = httpx.Response(
        200,
        json={"error_code": 0},
        headers=[
            ("Set-Cookie", "SESSIONID=test; Path=/"),
            ("Set-Cookie", "XSRF-TOKEN=first; Path=/"),
            ("Set-Cookie", "XSRF-TOKEN=another; Path=/tums"),
        ],
    )
    transport = Script(auth)
    with SMBCloud("u", "p", transport=transport) as cloud, pytest.raises(ProtocolError) as info:
        cloud.get_enterprises()
    assert transport.paths == [LOGIN]
    assert "another" not in str(info.value)


@pytest.mark.parametrize("account_type", ["0", "1"])
def test_from_env(monkeypatch: pytest.MonkeyPatch, account_type: str) -> None:
    monkeypatch.setenv("TPLINK_USERNAME", "test-user")
    monkeypatch.setenv("TPLINK_PASSWORD", "test-pass")
    monkeypatch.setenv("TPLINK_ACCOUNT_TYPE", account_type)
    transport = Script(login(), inventory())
    with SMBCloud.from_env(transport=transport) as cloud:
        assert cloud.get_enterprises() == []
    body = json.loads(transport.requests[0].content)
    assert body["username"] == "test-user"
    assert body["password"] == "test-pass"
    assert body["accountType"] == int(account_type)


@pytest.mark.parametrize(
    ("username", "password", "account_type"),
    [(None, "p", None), ("u", None, None), ("u", "p", "2"), ("u", "p", "invalid")],
)
def test_invalid_environment_rejected_locally(
    monkeypatch: pytest.MonkeyPatch,
    username: str | None,
    password: str | None,
    account_type: str | None,
) -> None:
    for key, value in (
        ("TPLINK_USERNAME", username),
        ("TPLINK_PASSWORD", password),
        ("TPLINK_ACCOUNT_TYPE", account_type),
    ):
        if value is None:
            monkeypatch.delenv(key, raising=False)
        else:
            monkeypatch.setenv(key, value)
    with pytest.raises(ValueError):
        SMBCloud.from_env(transport=Script())


@pytest.mark.parametrize("timeout", [0, -1, float("inf"), float("nan")])
def test_invalid_timeout_rejected_locally(timeout: float) -> None:
    with pytest.raises(ValueError):
        SMBCloud("u", "p", timeout=timeout, transport=Script())


@pytest.mark.parametrize(
    ("step", "error", "code"),
    [
        (reject(-80129), VerificationRequired, -80129),
        (reject(-80130), VerificationRequired, -80130),
        (reject(-80168), VerificationRequired, -80168),
        (reject(-80158), AuthenticationError, -80158),
        (reject(-80172), AuthenticationError, -80172),
        (reject(-82402), AuthenticationError, -82402),
        (reject(-999), AuthenticationError, -999),
        (httpx.Response(401), AuthenticationError, 401),
        (httpx.Response(403), AuthenticationError, 403),
        (httpx.Response(503), RequestError, 503),
        (httpx.ConnectTimeout("private-response-field"), RequestError, None),
        (httpx.Response(200, json={"error_code": 0}), ProtocolError, None),
        (login("OTHER=mock"), ProtocolError, None),
        (login("SESSIONID="), ProtocolError, None),
    ],
)
def test_unsuccessful_login_never_retries(
    step: httpx.Response | httpx.TransportError, error: type[SMBCloudError], code: int | None
) -> None:
    transport = Script(step)
    with (
        SMBCloud("user-input", "pass-input", transport=transport) as cloud,
        pytest.raises(error) as info,
    ):
        cloud.get_enterprises()
    assert type(info.value) is error
    assert info.value.code == code
    assert "private-response-field" not in str(info.value)
    assert "user-input" not in str(info.value)
    assert "pass-input" not in str(info.value)
    assert transport.paths == [LOGIN]


@pytest.mark.parametrize(
    "step",
    [httpx.Response(502), httpx.Response(503), httpx.Response(504), httpx.ReadTimeout("slow")],
)
def test_transient_read_retries_once(step: httpx.Response | httpx.TransportError) -> None:
    transport = Script(login(), step, inventory())
    with SMBCloud("u", "p", transport=transport) as cloud:
        assert cloud.get_enterprises() == []
    assert transport.paths == [LOGIN, READ, READ]


def test_persistent_transport_failure_stops() -> None:
    transport = Script(login(), httpx.ReadTimeout("slow"), httpx.Response(503))
    with SMBCloud("u", "p", transport=transport) as cloud, pytest.raises(RequestError) as info:
        cloud.get_enterprises()
    assert info.value.code == 503
    assert transport.paths == [LOGIN, READ, READ]


@pytest.mark.parametrize("expired", [httpx.Response(401), reject(-82402), reject(-80125)])
def test_session_expiry_renews_once_and_replaces_old_cookies(expired: httpx.Response) -> None:
    transport = Script(login(), expired, login("SESSIONID=new"), inventory())
    with SMBCloud("u", "p", transport=transport) as cloud:
        assert cloud.get_enterprises() == []
    assert transport.paths == [LOGIN, READ, LOGIN, READ]
    first, _, refreshed, retry = transport.requests
    assert json.loads(first.content) == json.loads(refreshed.content)
    assert "cookie" not in refreshed.headers and "x-xsrf-token" not in refreshed.headers
    assert "SESSIONID=new" in retry.headers["cookie"]


def test_repeated_expiry_exposes_public_auth_error() -> None:
    transport = Script(login(), httpx.Response(401), login(), reject(-82402))
    with (
        SMBCloud("u", "p", transport=transport) as cloud,
        pytest.raises(AuthenticationError) as info,
    ):
        cloud.get_enterprises()
    assert type(info.value) is AuthenticationError and info.value.code == -82402
    assert transport.paths == [LOGIN, READ, LOGIN, READ]


@pytest.mark.parametrize(
    ("response", "error"),
    [
        (httpx.Response(302, headers={"Location": "https://example.invalid"}), RequestError),
        (httpx.Response(403), RequestError),
        (httpx.Response(429), RequestError),
        (httpx.Response(500), RequestError),
        (reject(-80129), VerificationRequired),
        (reject(-999), CloudError),
        (httpx.Response(200, text="<html>private-response-field</html>"), ProtocolError),
        (httpx.Response(200, json=[]), ProtocolError),
        (httpx.Response(200, json={"error_code": False}), ProtocolError),
        (httpx.Response(200, json={"error_code": "0"}), ProtocolError),
        (httpx.Response(200, json={"result": []}), ProtocolError),
    ],
)
def test_permanent_read_errors_fail_without_retry_or_body_leaks(
    response: httpx.Response, error: type[Exception]
) -> None:
    transport = Script(login(), response)
    with SMBCloud("u", "p", transport=transport) as cloud, pytest.raises(error) as info:
        cloud.get_enterprises()
    assert "private-response-field" not in str(info.value)
    assert transport.paths == [LOGIN, READ]
