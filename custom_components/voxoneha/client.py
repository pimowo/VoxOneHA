"""WebSocket state stream client (``GET /api/v2/ws``, ``voxone.v2``) with reconnect.

Read-only channel: every change of the device state arrives here; every command goes through
REST (api.py). Behaviour required by MAIN ``docs/GEN2_API.md`` ("Sesja"):
- reconnect after any loss with a growing backoff (RECONNECT_BACKOFF), start every connection
  from a fresh ``snapshot``;
- close 4001 ``session_ended`` or a 401 handshake: log in again (the 8 h absolute session limit
  ends like this too), then reconnect;
- ``503 setup_required``: stop hammering the device (SETUP_REQUIRED_RETRY_S);
- ``503 ws_limit``: wait ``Retry-After`` (the device allows 4 streams);
- answer the server's pings (aiohttp autoping) — that alone keeps the session alive; no server
  frame for WS_SILENCE_S means a restarted device: reconnect;
- a seq gap: ``resync`` (new snapshot).
Never logs the cookie, CSRF token, password or any URL with a query.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from contextlib import suppress

import aiohttp

from .api import VoxOneApi
from .const import (
    RECONNECT_BACKOFF,
    SETUP_REQUIRED_RETRY_S,
    WS_PROTOCOL,
    WS_SILENCE_S,
)
from .exceptions import (
    VoxOneAuthError,
    VoxOneConnectionError,
    VoxOneError,
    VoxOneRateLimitedError,
    VoxOneSetupRequiredError,
)
from .protocol import APPLIED, INVALID, RESYNC, ProtocolError, StateModel

_LOGGER = logging.getLogger(__name__)

CLOSE_SESSION_ENDED = 4001


class VoxOneStream:
    """Keeps one state stream open and mirrors it in ``model``."""

    def __init__(
        self,
        api: VoxOneApi,
        session: aiohttp.ClientSession,
        *,
        backoff: tuple[float, ...] = RECONNECT_BACKOFF,
        silence_s: float = WS_SILENCE_S,
    ) -> None:
        self.api = api
        self._http = session
        self.model = StateModel()
        self.on_update: Callable[[], None] | None = None
        self.on_connection: Callable[[bool], None] | None = None
        self.on_auth_failed: Callable[[], None] | None = None
        self._backoff = backoff
        self._silence = silence_s
        self._task: asyncio.Task[None] | None = None
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._synced = asyncio.Event()
        self._stopping = False
        self.connected = False
        self.last_error: str | None = None  # short reason, no secret
        self.connects = 0
        self.resyncs = 0

    async def start(self) -> None:
        if self._task is None or self._task.done():
            self._stopping = False
            self._task = asyncio.create_task(self._run(), name=f"voxone-ws-{self.api.host}")

    async def stop(self) -> None:
        self._stopping = True
        if self._ws is not None and not self._ws.closed:
            with suppress(aiohttp.ClientError, RuntimeError):
                await self._ws.close()
        if self._task is not None and self._task is not asyncio.current_task():
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task
        self._task = None
        self._set_connected(False)

    async def wait_synced(self, seconds: float) -> None:
        async with asyncio.timeout(seconds):
            await self._synced.wait()

    def _set_connected(self, on: bool) -> None:
        if on == self.connected:
            return
        self.connected = on
        if not on:
            self._synced.clear()
        if self.on_connection:
            self.on_connection(on)

    async def _run(self) -> None:
        failures = 0
        while not self._stopping:
            delay: float | None = None
            try:
                if not self.api.has_session:
                    await self.api.login()
                result = await self._session()
                failures = 0 if result == "synced" else failures + 1
                if result == "relogin":
                    self.api.drop_session()
                    delay = 0
            except VoxOneAuthError:
                self.last_error = "invalid_auth"
                _LOGGER.warning(
                    "VoxOne %s: password rejected; reconfigure the integration", self.api.host
                )
                if self.on_auth_failed:
                    self.on_auth_failed()
                return
            except VoxOneSetupRequiredError:
                self.last_error = "setup_required"
                delay = SETUP_REQUIRED_RETRY_S
            except VoxOneRateLimitedError as err:
                self.last_error = "rate_limited"
                delay = max(err.retry_after, 1)
            except _WsLimitError as err:
                self.last_error = "ws_limit"
                delay = max(err.retry_after, 5)
            except (
                VoxOneConnectionError,
                VoxOneError,
                aiohttp.ClientError,
                OSError,
                TimeoutError,
            ) as err:
                self.last_error = type(err).__name__
                failures += 1
            except ProtocolError:
                self.last_error = "protocol"
                failures += 1
            self._set_connected(False)
            if self._stopping:
                break
            if delay is None:
                delay = self._backoff[min(max(failures, 1), len(self._backoff)) - 1]
            _LOGGER.debug(
                "VoxOne %s: stream down (%s), next attempt in %.0f s",
                self.api.host,
                self.last_error,
                delay,
            )
            await asyncio.sleep(delay)

    async def _session(self) -> str:
        """One connection: 'synced' after a normal end, 'relogin' when the session ended."""
        try:
            ws = await self._http.ws_connect(
                self.api.ws_url,
                headers=self.api.cookie_header(),
                protocols=(WS_PROTOCOL,),
                autoping=True,
                heartbeat=None,
                timeout=aiohttp.ClientWSTimeout(ws_receive=None, ws_close=5),
            )
        except aiohttp.WSServerHandshakeError as err:
            if err.status == 401:
                self.last_error = "unauthenticated"
                return "relogin"
            if err.status == 503:
                retry = None
                with suppress(TypeError, ValueError, AttributeError):
                    retry = float(err.headers.get("Retry-After"))  # type: ignore[union-attr]
                if retry is None:  # setup_required carries no Retry-After, ws_limit 5 s
                    raise VoxOneSetupRequiredError("setup required") from None
                raise _WsLimitError(retry) from None
            raise VoxOneConnectionError(f"handshake HTTP {err.status}") from None
        self._ws = ws
        self.connects += 1
        self.model.reset()
        synced = False
        try:
            while True:
                try:
                    msg = await asyncio.wait_for(ws.receive(), timeout=self._silence)
                except TimeoutError:
                    self.last_error = "silent"
                    return "synced" if synced else "failed"
                if msg.type == aiohttp.WSMsgType.TEXT:
                    result = self.model.apply(msg.data)
                    if result == INVALID:
                        self.last_error = "invalid_message"
                        return "failed"
                    if result == RESYNC:
                        self.resyncs += 1
                        await ws.send_json({"type": "resync"})
                        continue
                    if result == APPLIED:
                        if not synced and self.model.synced:
                            synced = True
                            self._synced.set()
                            self._set_connected(True)
                        if self.on_update:
                            self.on_update()
                    continue
                if msg.type in (
                    aiohttp.WSMsgType.CLOSE,
                    aiohttp.WSMsgType.CLOSING,
                    aiohttp.WSMsgType.CLOSED,
                ):
                    code = ws.close_code
                    self.last_error = f"closed_{code}"
                    if code == CLOSE_SESSION_ENDED:
                        return "relogin"
                    return "synced" if synced else "failed"
                if msg.type == aiohttp.WSMsgType.ERROR:
                    self.last_error = "ws_error"
                    return "synced" if synced else "failed"
                # binary / ping / pong: nothing (aiohttp answers pings itself)
        finally:
            with suppress(aiohttp.ClientError, RuntimeError):
                await ws.close()
            self._ws = None


class _WsLimitError(VoxOneError):
    def __init__(self, retry_after: float) -> None:
        super().__init__("ws_limit")
        self.retry_after = retry_after
