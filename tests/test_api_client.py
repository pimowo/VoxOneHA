"""REST auth/CSRF and the WebSocket stream client against the fake GEN2 device (real HTTP/WS).

Covers: login keeps the session and CSRF in memory only; writes carry them; a lost session
(401) and a CSRF reject (403) log in again once; wrong password / rate limit / setup_required
raise their own errors; the secrets never appear in repr, exceptions or logs; the stream syncs
from hello + snapshot, applies updates, asks for a resync on a seq gap, logs in again after 4001
and after a 401 handshake, waits on ws_limit, reconnects after a silent stream.
"""

from __future__ import annotations

import logging
import unittest

import aiohttp
from aiohttp.test_utils import TestServer

from custom_components.voxoneha.api import VoxOneApi
from custom_components.voxoneha.client import VoxOneStream
from custom_components.voxoneha.exceptions import (
    VoxOneApiError,
    VoxOneAuthError,
    VoxOneRateLimitedError,
    VoxOneSetupRequiredError,
)

from .fake_device import FakeDevice, wait_for

PASSWORD = "correct horse battery"


class Base(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.dev = FakeDevice(PASSWORD)
        self.server = TestServer(self.dev.app)
        await self.server.start_server()
        self.http = aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar())
        self.api = VoxOneApi(self.http, "127.0.0.1", self.server.port, PASSWORD)

    async def asyncTearDown(self) -> None:
        await self.http.close()
        await self.server.close()

    def assert_no_secrets(self, text: str) -> None:
        self.assertNotIn(PASSWORD, text)
        for sid, csrf in self.dev.sessions.items():
            self.assertNotIn(sid, text)
            self.assertNotIn(csrf, text)


class ApiTest(Base):
    async def test_login_and_writes_carry_cookie_and_csrf(self) -> None:
        with self.assertLogs("custom_components.voxoneha", level=logging.DEBUG) as logs:
            await self.api.select_source("home_assistant")
            await self.api.playback("volume", volume=30)
        self.assertEqual(self.dev.logins, 1)
        self.assertEqual(
            self.dev.writes,
            [
                ("/api/v2/sources", {"source": "home_assistant"}),
                ("/api/v2/playback", {"action": "volume", "volume": 30}),
            ],
        )
        self.assert_no_secrets(repr(self.api) + "\n".join(logs.output))
        self.assertIn("Cookie", self.api.cookie_header())

    async def test_lost_session_and_csrf_reject_log_in_again_once(self) -> None:
        await self.api.playback("play")
        self.dev.kill_sessions()  # device restart / logout elsewhere / 8 h
        await self.api.playback("stop")
        self.assertEqual(self.dev.logins, 2)
        sid = next(iter(self.dev.sessions))
        self.dev.sessions[sid] = "rotated"  # CSRF no longer matches
        await self.api.playback("stop")
        self.assertEqual(self.dev.logins, 3)
        self.assertEqual(len(self.dev.writes), 3)

    async def test_errors(self) -> None:
        with self.assertRaises(VoxOneApiError) as cm:
            await self.api.ha_media("http://ha.local/x.mp3?authSig=SECRET", title="T")
        self.assertEqual(
            (cm.exception.status, cm.exception.code, cm.exception.reason),
            (409, "source_not_active", "radio"),
        )
        self.assertNotIn("SECRET", str(cm.exception))
        self.assertEqual(
            self.dev.writes[-1],
            ("/api/v2/ha/media", {"url": "http://ha.local/x.mp3?authSig=SECRET", "title": "T"}),
        )
        bad = VoxOneApi(self.http, "127.0.0.1", self.server.port, "wrong password!")
        with self.assertRaises(VoxOneAuthError) as cm2:
            await bad.login()
        self.assertNotIn("wrong password!", str(cm2.exception) + repr(bad))
        self.dev.rate_limited = True
        with self.assertRaises(VoxOneRateLimitedError) as cm3:
            await bad.login()
        self.assertEqual(cm3.exception.retry_after, 30)
        self.dev.rate_limited = False
        self.dev.account = "none"
        with self.assertRaises(VoxOneSetupRequiredError):
            await VoxOneApi(self.http, "127.0.0.1", self.server.port, PASSWORD).login()
        info = await self.api.session_info()
        self.assertEqual(info["account"], "none")


class StreamTest(Base):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.stream = VoxOneStream(self.api, self.http, backoff=(0.05, 0.1), silence_s=0.6)
        self.updates = 0
        self.stream.on_update = self._count

    def _count(self) -> None:
        self.updates += 1

    async def asyncTearDown(self) -> None:
        await self.stream.stop()
        await super().asyncTearDown()

    async def test_sync_update_gap_and_resync(self) -> None:
        await self.stream.start()
        await self.stream.wait_synced(5)
        self.assertTrue(self.stream.connected)
        self.assertEqual(self.stream.model.firmware, "2.0.12")
        await self.dev.push("audio", {"state": "playing", "activeSource": "radio", "stationId": 3})
        await wait_for(lambda: self.stream.model.audio.get("state") == "playing")
        self.dev.gap = True
        await self.dev.push("audio", {"state": "idle", "activeSource": "radio"})
        await wait_for(lambda: self.dev.resyncs == 1)
        await wait_for(lambda: self.stream.model.audio.get("state") == "idle")
        self.assertEqual(self.stream.resyncs, 1)
        self.assertGreaterEqual(self.updates, 3)

    async def test_session_end_4001_logs_in_again(self) -> None:
        await self.stream.start()
        await self.stream.wait_synced(5)
        self.dev.kill_sessions()
        await self.dev.close_streams(4001)
        await wait_for(lambda: self.dev.logins == 2 and self.stream.connected and self.dev.streams)
        self.assertEqual(self.stream.connects, 2)

    async def test_handshake_401_ws_limit_and_silence(self) -> None:
        await self.api.login()
        self.dev.kill_sessions()  # the stored session is stale: 401 at the handshake
        self.dev.ws_full = True
        await self.stream.start()
        await wait_for(lambda: self.stream.last_error == "ws_limit")
        self.dev.ws_full = False
        await self.stream.wait_synced(
            10
        )  # the client waits >= 5 s after ws_limit (device: Retry-After 5)
        self.assertGreaterEqual(self.dev.logins, 2)
        before = self.stream.connects
        # the device restarts without a close frame: the stream just goes silent
        await wait_for(lambda: self.stream.connects > before, timeout=5)

    async def test_wrong_password_stops_and_reports(self) -> None:
        stream = VoxOneStream(
            VoxOneApi(self.http, "127.0.0.1", self.server.port, "nope nope nope"),
            self.http,
            backoff=(0.05,),
        )
        failed = []
        stream.on_auth_failed = lambda: failed.append(True)
        await stream.start()
        await wait_for(lambda: failed)
        self.assertEqual(stream.last_error, "invalid_auth")
        await stream.stop()


if __name__ == "__main__":
    unittest.main()
