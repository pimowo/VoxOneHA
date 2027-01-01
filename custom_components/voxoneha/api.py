"""REST client of the VoxOne GEN2 API (``/api/v2``): session cookie + CSRF, re-login.

No Home Assistant imports (unit-tested against a fake device). Secrets (password, session id,
CSRF token) live only in this object, are sent only in the request that needs them and never
appear in logs, exceptions or repr. Media URLs handed to ``ha_media`` are never logged either.

Auth (MAIN ``docs/GEN2_API.md``): ``POST /api/v2/auth/login {"password"}`` answers the session in
``Set-Cookie: vx_session=…`` and the CSRF token in the body; every write carries the cookie and
``X-CSRF-Token``. A non-browser client sends no ``Origin`` (accepted by the device). Sessions are
in RAM on the device (restart, logout elsewhere, 15 min idle, 8 h absolute): a 401 on a call,
or a 403 ``csrf_reject``, means "log in again" and the call is retried once.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import aiohttp

from .const import (
    PATH_HA_MEDIA,
    PATH_LOGIN,
    PATH_PLAYBACK,
    PATH_SESSION,
    PATH_SOURCES,
    PATH_STATIONS,
    PATH_SYSTEM,
    REQUEST_TIMEOUT,
    SESSION_COOKIE,
)
from .exceptions import (
    VoxOneApiError,
    VoxOneAuthError,
    VoxOneConnectionError,
    VoxOneRateLimitedError,
    VoxOneSetupRequiredError,
)

_LOGGER = logging.getLogger(__name__)


def _retry_after(headers: Any) -> float | None:
    try:
        return float(headers.get("Retry-After"))
    except (TypeError, ValueError):
        return None


class VoxOneApi:
    """One device; not thread-safe (Home Assistant event loop)."""

    def __init__(
        self, session: aiohttp.ClientSession, host: str, port: int, password: str | None
    ) -> None:
        self._http = session
        self.host = host
        self.port = port
        self._password = password or ""
        self._sid: str | None = None
        self._csrf: str | None = None
        self._login_lock = asyncio.Lock()
        self.logins = 0  # successful logins (diagnostics, tests)

    def __repr__(self) -> str:  # never the secrets
        return f"VoxOneApi({self.host}:{self.port}, session={'yes' if self._sid else 'no'})"

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    @property
    def ws_url(self) -> str:
        return f"ws://{self.host}:{self.port}/api/v2/ws"

    @property
    def has_session(self) -> bool:
        return self._sid is not None

    def cookie_header(self) -> dict[str, str]:
        """Header for the WebSocket handshake (the same session as REST)."""
        return {"Cookie": f"{SESSION_COOKIE}={self._sid}"} if self._sid else {}

    def drop_session(self) -> None:
        self._sid = None
        self._csrf = None

    async def _raw(
        self, method: str, path: str, body: Any = None, headers: dict[str, str] | None = None
    ) -> tuple[int, Any, Any]:
        """(status, json or None, response headers/cookies)."""
        try:
            async with asyncio.timeout(REQUEST_TIMEOUT):
                async with self._http.request(
                    method,
                    self.base_url + path,
                    json=body,
                    headers=headers or {},
                    allow_redirects=False,
                ) as resp:
                    try:
                        data = await resp.json(content_type=None)
                    except (aiohttp.ContentTypeError, ValueError):
                        data = None
                    return resp.status, data, resp
        except (TimeoutError, aiohttp.ClientError, OSError) as err:
            raise VoxOneConnectionError(f"{type(err).__name__} talking to {self.host}") from None

    @staticmethod
    def _error(status: int, data: Any, resp: Any) -> VoxOneApiError:
        err = data.get("error") if isinstance(data, dict) else None
        code = (
            err.get("code")
            if isinstance(err, dict) and isinstance(err.get("code"), str)
            else "http_error"
        )
        message = err.get("message", "") if isinstance(err, dict) else ""
        reason = err.get("reason") if isinstance(err, dict) else None
        return VoxOneApiError(
            status,
            code,
            message if isinstance(message, str) else "",
            reason if isinstance(reason, str) else None,
            _retry_after(resp.headers),
        )

    async def session_info(self) -> dict[str, Any]:
        """Public ``GET /api/v2/auth/session``: account state, password policy (no secret)."""
        status, data, resp = await self._raw("GET", PATH_SESSION)
        if status != 200 or not isinstance(data, dict) or data.get("api") != "voxone.v2":
            raise VoxOneConnectionError(f"not a VoxOne GEN2 device (HTTP {status})")
        return data

    async def login(self) -> None:
        async with self._login_lock:
            await self._login_locked()

    async def _login_locked(self) -> None:
        self.drop_session()
        status, data, resp = await self._raw("POST", PATH_LOGIN, {"password": self._password})
        if status == 200 and isinstance(data, dict):
            morsel = resp.cookies.get(SESSION_COOKIE)
            csrf = data.get("csrfToken")
            if morsel is None or not morsel.value or not isinstance(csrf, str):
                raise VoxOneConnectionError("login answer without a session")
            self._sid = morsel.value
            self._csrf = csrf
            self.logins += 1
            _LOGGER.debug("VoxOne %s: logged in", self.host)
            return
        e = self._error(status, data, resp)
        if status == 401:
            raise VoxOneAuthError("invalid password")
        if status == 429:
            raise VoxOneRateLimitedError(e.retry_after or 30)
        if status == 503 and e.code == "setup_required":
            raise VoxOneSetupRequiredError("the device has no administrator account")
        raise e

    async def request(
        self, method: str, path: str, body: Any = None, *, auth: bool = True
    ) -> tuple[int, Any]:
        """Authenticated call; error documents raise VoxOneApiError. 2xx -> (status, json)."""
        for attempt in (0, 1):
            headers: dict[str, str] = {}
            if auth:
                if self._sid is None:
                    await self.login()
                headers.update(self.cookie_header())
                if method != "GET" and self._csrf:
                    headers["X-CSRF-Token"] = self._csrf
            status, data, resp = await self._raw(method, path, body, headers)
            if 200 <= status < 300:
                return status, data
            e = self._error(status, data, resp)
            relogin = status == 401 or (status == 403 and e.code == "csrf_reject")
            if auth and relogin and attempt == 0:
                _LOGGER.debug("VoxOne %s: session ended (%s), logging in again", self.host, e.code)
                self.drop_session()
                continue
            if status == 503 and e.code == "setup_required":
                raise VoxOneSetupRequiredError("the device has no administrator account")
            raise e
        raise VoxOneConnectionError("unreachable")  # pragma: no cover

    # ---- calls ----

    async def system(self) -> dict[str, Any]:
        return (await self.request("GET", PATH_SYSTEM, auth=False))[1]

    async def sources(self) -> dict[str, Any]:
        return (await self.request("GET", PATH_SOURCES, auth=False))[1]

    async def stations(self) -> list[dict[str, Any]]:
        data = (await self.request("GET", PATH_STATIONS))[1]
        items = data.get("stations") if isinstance(data, dict) else None
        if not isinstance(items, list):
            items = (
                data.get("list")
                if isinstance(data, dict) and isinstance(data.get("list"), list)
                else []
            )
        # id and name only: station URLs (may hold tokens) are not kept
        return [
            {
                "id": s["id"],
                "name": s.get("name") if isinstance(s.get("name"), str) else str(s["id"]),
            }
            for s in items
            if isinstance(s, dict) and isinstance(s.get("id"), int)
        ]

    async def select_source(self, source: str) -> dict[str, Any]:
        return (await self.request("PUT", PATH_SOURCES, {"source": source}))[1]

    async def playback(self, action: str, **fields: Any) -> dict[str, Any]:
        return (await self.request("POST", PATH_PLAYBACK, {"action": action, **fields}))[1]

    async def ha_media(
        self,
        url: str,
        *,
        title: str | None = None,
        artist: str | None = None,
        album: str | None = None,
        content_type: str | None = None,
        length: int | None = None,
    ) -> dict[str, Any]:
        """``POST /api/v2/ha/media``; the metadata travels in its own fields, never in the URL."""
        body: dict[str, Any] = {"url": url}
        for key, value in (
            ("title", title),
            ("artist", artist),
            ("album", album),
            ("contentType", content_type),
        ):
            if value:
                body[key] = value
        if isinstance(length, int) and length >= 0:
            body["length"] = length
        return (await self.request("POST", PATH_HA_MEDIA, body))[1]
