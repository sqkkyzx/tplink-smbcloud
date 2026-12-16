"""Cookie-based login and bounded recovery for the SMBCloud web console."""

from __future__ import annotations

import math
import time
from collections.abc import Iterator
from contextlib import contextmanager
from threading import RLock
from typing import Any, NoReturn
from urllib.parse import unquote
from uuid import uuid4

import httpx

from ._validation import parse_json
from .errors import (
    AuthenticationError,
    CloudError,
    ProtocolError,
    RequestError,
    VerificationRequired,
    WriteOutcomeUnknown,
)

_ORIGIN = "https://smbcloud.tp-link.com.cn"
_LOGIN = "/tums/account/v1/login"
_EXPIRED = {-82402, -80125}
_CHALLENGES = {-80129, -80130, -80168}


class _Expired(AuthenticationError):
    """Only this explicit error permits a read to renew the session."""


def _result(response: httpx.Response, *, login: bool) -> object:
    if response.status_code == 401 and not login:
        raise _Expired("Session expired", code=401)
    if not response.is_success:
        if login and response.status_code in (401, 403):
            raise AuthenticationError("Login rejected", code=response.status_code)
        raise RequestError("HTTP request failed", code=response.status_code)
    try:
        data = parse_json(response.content)
    except (ValueError, RecursionError):
        raise ProtocolError("Expected JSON from the cloud") from None
    if not isinstance(data, dict):
        raise ProtocolError("Expected a cloud response object")
    code = data.get("error_code", data.get("code"))
    if type(code) is not int:
        raise ProtocolError("Missing or invalid cloud error code")
    if "code" in data and (type(data["code"]) is not int or data["code"] != code):
        raise ProtocolError("Conflicting cloud error codes")
    if code == 0:
        if data.get("success", True) is not True:
            raise ProtocolError("Conflicting cloud success flag")
        return data.get("result")
    return _raise_cloud_error(code, login=login)


def _raise_cloud_error(code: int, *, login: bool) -> NoReturn:
    if code in _CHALLENGES:
        raise VerificationRequired(
            "Complete interactive verification in the web console", code=code
        )
    if code == -80158:
        raise AuthenticationError("Select account_type 0 (main) or 1 (subaccount)", code=code)
    if code == -80172:
        raise AuthenticationError("Reset the password in the web console", code=code)
    if login:
        raise AuthenticationError("Login rejected", code=code)
    if code in _EXPIRED:
        raise _Expired("Session expired", code=code)
    raise CloudError("Cloud rejected the request", code=code)


class WebSession:
    def __init__(
        self,
        username: str,
        password: str,
        *,
        account_type: int | None,
        timeout: float,
        transport: httpx.BaseTransport | None,
    ) -> None:
        if not isinstance(username, str) or not username.strip():
            raise ValueError("Set TPLINK_USERNAME or supply a username")
        if not isinstance(password, str) or not password:
            raise ValueError("Set TPLINK_PASSWORD or supply a password")
        if account_type is not None and (
            type(account_type) is not int or account_type not in (0, 1)
        ):
            raise ValueError("account_type must be 0 or 1")
        if type(timeout) not in (float, int) or not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("timeout must be a finite, positive number of seconds")

        self._credentials: dict[str, Any] = {
            "username": username,
            "password": password,
            "terminalUUID": f"iOSchrome157.0-{uuid4()}",
        }
        if account_type is not None:
            self._credentials["accountType"] = account_type
        self._http = httpx.Client(
            base_url=_ORIGIN,
            headers={
                "Origin": _ORIGIN,
                "Referer": f"{_ORIGIN}/index.html",
                "Content-Type": "application/json;charset=UTF-8",
                "Accept": "application/json, text/plain, */*",
                "type": "web",
            },
            timeout=timeout,
            transport=transport,
            trust_env=False,
            follow_redirects=False,
        )
        self._authenticated = False
        self._lock = RLock()

    @contextmanager
    def serialized(self) -> Iterator[None]:
        """Keep preflight, dispatch and readback together within this client."""
        with self._lock:
            yield

    def close(self) -> None:
        with self._lock:
            self._authenticated = False
            self._credentials.clear()
            self._http.cookies.clear()
            self._http.close()

    def login(self) -> None:
        with self._lock:
            if self._http.is_closed:
                raise RequestError("Client is closed")
            self._authenticated = False
            self._http.cookies.clear()
            self._send(_LOGIN, self._credentials, read=False)
            if not any(
                c.name in {"SESSIONID", "CLOUDSESSIONID"} and c.value and not c.is_expired()
                for c in self._http.cookies.jar
            ):
                raise ProtocolError("Login succeeded without a session cookie")
            self._authenticated = True

    def _send(self, path: str, body: dict[str, Any], *, read: bool) -> object:
        login = path == _LOGIN
        headers = {"Referer": f"{_ORIGIN}/login.html"} if login else {}
        try:
            token = self._http.cookies.get("XSRF-TOKEN")
            if token:
                headers["X-XSRF-TOKEN"] = unquote(token)
        except httpx.CookieConflict:
            raise ProtocolError("Conflicting verification cookies") from None

        for attempt in range(2):
            try:
                response = self._http.post(path, json=body, headers=headers)
            except httpx.TransportError:
                if not read or attempt:
                    raise RequestError("Network failure contacting SMBCloud") from None
            except (httpx.HTTPError, UnicodeError):
                raise RequestError("Could not process HTTP request or response") from None
            else:
                if not read or attempt or response.status_code not in (502, 503, 504):
                    return _result(response, login=login)
            time.sleep(0.25)
        raise AssertionError("Retry limit exceeded")

    def read(self, path: str, body: dict[str, Any]) -> object:
        with self._lock:
            if not self._authenticated:
                self.login()
            try:
                return self._send(path, body, read=True)
            except _Expired:
                self.login()
            try:
                return self._send(path, body, read=True)
            except _Expired as exc:
                self._authenticated = False
                raise AuthenticationError("New session expired", code=exc.code) from None

    def write(self, path: str, body: dict[str, Any]) -> object:
        # No login or automatic replay after dispatch, even on session expiry.
        with self._lock:
            if not self._authenticated:
                self.login()
            try:
                return self._send(path, body, read=False)
            except _Expired as exc:
                self._authenticated = False
                raise AuthenticationError("Session expired during write", code=exc.code) from None
            except (RequestError, ProtocolError) as exc:
                raise WriteOutcomeUnknown(
                    "Write outcome unknown. Check the device before any further action",
                    code=exc.code,
                ) from None
