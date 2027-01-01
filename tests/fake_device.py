"""A small fake VoxOne GEN2 device (aiohttp) for the REST / WebSocket client tests.

Follows the MAIN rules the client depends on: login -> Set-Cookie vx_session + csrfToken; writes
need the cookie and X-CSRF-Token (403 csrf_reject otherwise); an unknown session -> 401; the
stream answers hello + snapshot, then updates; a session kill closes the stream with 4001.
Test knobs: ``password``, ``account`` ("ready" / "none" -> 503 setup_required), ``rate_limited``,
``ws_full``, ``silent`` (stream sends nothing after the snapshot), ``gap`` (skip a seq once).
"""

from __future__ import annotations

import asyncio
import secrets
from typing import Any

from aiohttp import WSCloseCode, web


class FakeDevice:
    def __init__(self, password: str = "correct horse battery") -> None:
        self.password = password
        self.account = "ready"
        self.rate_limited = False
        self.ws_full = False
        self.silent = False
        self.gap = False
        self.sessions: dict[str, str] = {}  # sid -> csrf
        self.logins = 0
        self.writes: list[tuple[str, Any]] = []
        self.resyncs = 0
        self.streams: list[web.WebSocketResponse] = []
        self.state: dict[str, Any] = {
            "audio": {"state": "idle", "activeSource": "radio"},
            "sources": {
                "active": "radio",
                "switching": False,
                "available": [{"id": "radio", "name": "Radio internetowe", "active": True}],
                "homeAssistant": {"state": "idle", "mediaId": 0},
            },
            "system": {
                "firmware": "2.0.12",
                "uptimeS": 5,
                "network": {"state": "connected", "rssi": -50},
            },
        }
        self.revs = {k: 1 for k in self.state}
        self.app = web.Application()
        self.app.add_routes(
            [
                web.get("/api/v2/auth/session", self.session_info),
                web.post("/api/v2/auth/login", self.login),
                web.get("/api/v2/system", self.system),
                web.get("/api/v2/sources", self.sources),
                web.put("/api/v2/sources", self.write),
                web.post("/api/v2/playback", self.write),
                web.post("/api/v2/ha/media", self.write),
                web.get("/api/v2/ws", self.ws),
            ]
        )

    @staticmethod
    def err(status: int, code: str, headers: dict[str, str] | None = None) -> web.Response:
        return web.json_response(
            {"error": {"code": code, "message": code}}, status=status, headers=headers
        )

    def sid(self, request: web.Request) -> str | None:
        sid = request.cookies.get("vx_session")
        return sid if sid in self.sessions else None

    async def session_info(self, request: web.Request) -> web.Response:
        return web.json_response(
            {"api": "voxone.v2", "account": self.account, "authenticated": False}
        )

    async def login(self, request: web.Request) -> web.Response:
        if self.account != "ready":
            return self.err(503, "setup_required")
        if self.rate_limited:
            return self.err(429, "rate_limited", {"Retry-After": "30"})
        body = await request.json()
        if body.get("password") != self.password:
            return self.err(401, "invalid_credentials")
        sid, csrf = secrets.token_hex(32), secrets.token_hex(32)
        self.sessions[sid] = csrf
        self.logins += 1
        r = web.json_response({"api": "voxone.v2", "authenticated": True, "csrfToken": csrf})
        r.set_cookie("vx_session", sid, httponly=True, samesite="Strict")
        return r

    async def system(self, request: web.Request) -> web.Response:
        return web.json_response({"api": "voxone.v2", **self.state["system"]})

    async def sources(self, request: web.Request) -> web.Response:
        return web.json_response({"api": "voxone.v2", **self.state["sources"]})

    async def write(self, request: web.Request) -> web.Response:
        sid = self.sid(request)
        if sid is None:
            return self.err(401, "unauthenticated")
        if request.headers.get("X-CSRF-Token") != self.sessions[sid]:
            return self.err(403, "csrf_reject")
        body = await request.json()
        self.writes.append((request.path, body))
        if (
            request.path == "/api/v2/ha/media"
            and self.state["sources"]["active"] != "home_assistant"
        ):
            return web.json_response(
                {"error": {"code": "source_not_active", "message": "x", "reason": "radio"}},
                status=409,
            )
        return web.json_response({"api": "voxone.v2", "result": "accepted"}, status=202)

    def kill_sessions(self) -> None:
        self.sessions.clear()

    async def close_streams(self, code: int) -> None:
        for ws in list(self.streams):
            await ws.close(code=code, message=b"session_ended")

    async def push(self, section: str, data: Any) -> None:
        self.state[section] = data
        self.revs[section] += 1
        for ws in list(self.streams):
            ws.seq += 1  # type: ignore[attr-defined]
            if self.gap:
                ws.seq += 1  # type: ignore[attr-defined]
                self.gap = False
            await ws.send_json(
                {
                    "type": "update",
                    "seq": ws.seq,
                    "section": section,  # type: ignore[attr-defined]
                    "rev": self.revs[section],
                    "data": data,
                }
            )

    async def ws(self, request: web.Request) -> web.StreamResponse:
        if self.ws_full:
            return self.err(503, "ws_limit", {"Retry-After": "1"})
        if self.account != "ready":
            return self.err(503, "setup_required")
        if self.sid(request) is None:
            return self.err(401, "unauthenticated")
        ws = web.WebSocketResponse(protocols=("voxone.v2",), autoping=True)
        await ws.prepare(request)
        ws.seq = 2  # type: ignore[attr-defined]
        await ws.send_json(
            {"type": "hello", "seq": 1, "protocol": 1, "api": "voxone.v2", "readOnly": True}
        )
        await ws.send_json(
            {"type": "snapshot", "seq": 2, "revs": dict(self.revs), "state": self.state}
        )
        self.streams.append(ws)
        try:
            async for msg in ws:
                data = msg.json()
                if data.get("type") == "resync":
                    self.resyncs += 1
                    ws.seq += 1  # type: ignore[attr-defined]
                    await ws.send_json(
                        {
                            "type": "snapshot",
                            "seq": ws.seq,
                            "revs": dict(self.revs),  # type: ignore[attr-defined]
                            "state": self.state,
                        }
                    )
                elif data.get("type") != "ping":
                    await ws.close(code=WSCloseCode.POLICY_VIOLATION, message=b"read_only")
        finally:
            self.streams.remove(ws)
        return ws


async def wait_for(pred, timeout: float = 5.0) -> None:
    async with asyncio.timeout(timeout):
        while not pred():
            await asyncio.sleep(0.02)
