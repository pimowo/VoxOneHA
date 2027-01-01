"""Orchestration of Home Assistant media (integration only) against a fake device that follows
the MAIN 2.0.12 rules (source manager + HA source): the switch stops the radio and remembers its
play intent, switching back resumes the last station only if it played, a media URL never switches.

Required scenarios (VOX-GEN2-26 §4): Radio PLAY -> HA media -> end -> Radio, the same station;
Radio STOP -> end -> Radio STOP; a manual change during HA media -> no override. Plus: HA already
active stays idle, error restores, rejected media restores and raises, STOP / standby do not
restore, newer media inherits the saved state (one restore), VoxOneBT comes back as the source.
"""

from __future__ import annotations

import asyncio
import unittest
from typing import Any

from custom_components.voxoneha.exceptions import VoxOneApiError
from custom_components.voxoneha.orchestrator import MediaOrchestrator, MediaRejectedError
from custom_components.voxoneha.protocol import StateModel


class FakeDevice:
    def __init__(self) -> None:
        self.now = 0.0
        self.active = "radio"
        self.radio_state = "idle"
        self.station: int | None = None
        self.last_station: int | None = None
        self.radio_was_playing = False
        self.ha = {"state": "idle", "mediaId": 0, "title": None}
        self.media_len = 5.0  # s until a media finishes
        self.media_fail = False
        self.media_tls_error: str | None = None  # MAIN 2.0.13: the media's certificate is refused
        self.https_refused = False  # MAIN 2.0.12: https:// -> 400 tls_unverified
        self.media_end_at: float | None = None
        self.bt_playing = False
        self.standby = False
        self.calls: list[tuple[Any, ...]] = []
        self.on_tick = None  # callable(dev) run on every wait (user actions)
        self.resume_on_return = True  # MAIN rule; False simulates a missed resume
        self.lag_model: StateModel | None = None  # the WS model lags the device for lag_ticks
        self.lag_ticks = 0
        self.steal_once = False  # the source changes between the switch and the media POST

    # ---- API (the orchestrator's Api protocol) ----

    async def select_source(self, source: str) -> dict[str, Any]:
        self.calls.append(("source", source))
        if source == self.active:
            return {"result": "unchanged"}
        if self.active == "radio":
            self.radio_was_playing = self.radio_state in ("playing", "connecting")
            self.radio_state = "idle"
            self.station = None
        if self.active == "home_assistant":
            self.ha = {**self.ha, "state": "idle", "title": None, "error": None, "httpStatus": None}
            self.media_end_at = None
        self.active = source
        if source == "radio":
            if self.radio_was_playing and self.resume_on_return:
                self.radio_state = "playing"
                self.station = self.last_station
            self.radio_was_playing = False
        return {"result": "changed", "active": source}

    async def ha_media(self, url: str, **kw: Any) -> dict[str, Any]:
        self.calls.append(("media", url, kw.get("title")))
        if self.steal_once:
            self.steal_once = False
            self.active = "radio"
        if self.active != "home_assistant":
            raise VoxOneApiError(409, "source_not_active", reason=self.active)
        if url.startswith("https://") and self.https_refused:
            raise VoxOneApiError(400, "tls_unverified")
        mid = self.ha["mediaId"] + 1
        self.ha = {"state": "connecting", "mediaId": mid, "title": kw.get("title")}
        self.media_end_at = self.now + self.media_len
        return {"result": "accepted", "mediaId": mid, "ticket": mid}

    async def playback(self, action: str, **fields: Any) -> dict[str, Any]:
        self.calls.append(("playback", action, fields.get("stationId")))
        if action == "play" and self.active == "radio":
            self.station = fields.get("stationId", self.last_station)
            self.last_station = self.station
            self.radio_state = "playing"
        if action == "stop" and self.active == "home_assistant":
            self.ha = {**self.ha, "state": "idle", "title": None}
            self.media_end_at = None
        if action == "stop" and self.active == "radio":
            self.radio_state = "idle"
            self.station = None
        return {"result": "accepted"}

    async def sources(self) -> dict[str, Any]:
        return {"active": self.active, "switching": False}  # REST: always current

    # ---- state ----

    def model(self) -> StateModel:
        if self.lag_ticks > 0 and self.lag_model is not None:
            return self.lag_model
        m = StateModel()
        m.sections = {
            "audio": {
                "state": self.radio_state if self.active == "radio" else "idle",
                "activeSource": self.active,
                "stationId": self.station,
                "lastStationId": self.last_station,
            },
            "sources": {
                "active": self.active,
                "switching": False,
                "available": [
                    {"id": "radio", "name": "Radio"},
                    {"id": "bluetooth", "name": "VoxOneBT"},
                    {"id": "home_assistant", "name": "Home Assistant"},
                ],
                "homeAssistant": dict(self.ha),
                "bluetooth": {
                    "state": "playing" if self.bt_playing else "ready",
                    "playing": self.bt_playing,
                },
            },
            "system": {"power": {"state": "standby" if self.standby else "on"}},
        }
        m.synced = True
        return m

    async def wait_change(self, seconds: float) -> None:
        await asyncio.sleep(0)  # a real wait yields to other tasks
        self.now += seconds
        self.lag_ticks = max(0, self.lag_ticks - 1)
        if self.media_end_at is not None and self.ha["state"] == "connecting":
            self.ha["state"] = "playing"
        if self.media_end_at is not None and self.now >= self.media_end_at:
            self.ha["state"] = "error" if self.media_fail or self.media_tls_error else "finished"
            if self.media_tls_error:
                self.ha["error"] = "tls"
                self.ha["tlsError"] = self.media_tls_error
            elif self.media_fail:
                self.ha["error"] = "http_status"
                self.ha["httpStatus"] = 404
            self.media_end_at = None
        if self.on_tick:
            self.on_tick(self)

    def play_station(self, sid: int) -> None:
        self.active = "radio"
        self.station = self.last_station = sid
        self.radio_state = "playing"


def orchestrator(dev: FakeDevice) -> MediaOrchestrator:
    return MediaOrchestrator(
        dev,
        dev.model,
        dev.wait_change,
        clock=lambda: dev.now,
        switch_timeout=3,
        media_max=60,
        restore_verify=2,
    )


URL = "http://ha.local:8123/api/tts_proxy/x.mp3"


class OrchestratorTest(unittest.IsolatedAsyncioTestCase):
    async def test_radio_playing_comes_back_to_the_same_station(self) -> None:
        dev = FakeDevice()
        dev.play_station(7)
        r = await orchestrator(dev).play(URL, title="Dzwonek")
        self.assertEqual((r.outcome, r.restored, r.media_id), ("finished", True, 1))
        self.assertEqual((dev.active, dev.radio_state, dev.station), ("radio", "playing", 7))
        self.assertIn(("media", URL, "Dzwonek"), dev.calls)
        self.assertEqual(
            [c for c in dev.calls if c[0] == "source"],
            [("source", "home_assistant"), ("source", "radio")],
        )
        self.assertNotIn(("playback", "play", 7), dev.calls)  # the device resumed it by itself

    async def test_radio_resume_missed_is_started_explicitly(self) -> None:
        dev = FakeDevice()
        dev.play_station(3)
        dev.resume_on_return = False
        r = await orchestrator(dev).play(URL)
        self.assertTrue(r.restored)
        self.assertEqual((dev.radio_state, dev.station), ("playing", 3))
        self.assertIn(("playback", "play", 3), dev.calls)

    async def test_radio_stopped_stays_stopped(self) -> None:
        dev = FakeDevice()
        dev.play_station(7)
        dev.radio_state = "idle"
        dev.station = None  # STOP: the last station stays known
        r = await orchestrator(dev).play(URL)
        self.assertEqual((r.outcome, r.restored), ("finished", True))
        self.assertEqual((dev.active, dev.radio_state), ("radio", "idle"))
        self.assertFalse([c for c in dev.calls if c[0] == "playback"])

    async def test_manual_source_change_is_not_overridden(self) -> None:
        dev = FakeDevice()
        dev.play_station(7)
        dev.media_len = 30

        def user(d: FakeDevice) -> None:
            if d.now >= 3 and d.active == "home_assistant":
                d.active = "bluetooth"  # the user picks VoxOneBT on the device

        dev.on_tick = user
        r = await orchestrator(dev).play(URL)
        self.assertEqual((r.outcome, r.restored), ("user_source", False))
        self.assertEqual(dev.active, "bluetooth")
        self.assertEqual([c for c in dev.calls if c[0] == "source"], [("source", "home_assistant")])

    async def test_user_stop_and_standby_do_not_restore(self) -> None:
        for action in ("stop", "standby"):
            dev = FakeDevice()
            dev.play_station(7)
            dev.media_len = 30

            def user(d: FakeDevice, action=action) -> None:
                if d.now >= 2 and d.ha["state"] == "playing":
                    if action == "stop":
                        d.ha = {**d.ha, "state": "idle"}
                        d.media_end_at = None
                    else:
                        d.standby = True

            dev.on_tick = user
            r = await orchestrator(dev).play(URL)
            self.assertEqual(
                (r.outcome, r.restored),
                ("user_stop" if action == "stop" else "standby", False),
                action,
            )
            self.assertEqual(dev.active, "home_assistant")

    async def test_ha_already_active_stays_idle(self) -> None:
        dev = FakeDevice()
        dev.active = "home_assistant"
        r = await orchestrator(dev).play(URL)
        self.assertEqual((r.outcome, r.restored), ("finished", False))
        self.assertEqual(dev.active, "home_assistant")
        self.assertFalse([c for c in dev.calls if c[0] == "source"])

    async def test_error_restores(self) -> None:
        dev = FakeDevice()
        dev.play_station(5)
        dev.media_fail = True
        r = await orchestrator(dev).play(URL)
        self.assertEqual((r.outcome, r.restored, r.error), ("error", True, "http_status 404"))
        self.assertEqual((dev.active, dev.station, dev.radio_state), ("radio", 5, "playing"))

    async def test_https_media_plays_and_tls_refusal_restores(self) -> None:
        # MAIN 2.0.13: https:// is accepted and verified on the device
        dev = FakeDevice()
        dev.play_station(5)
        r = await orchestrator(dev).play("https://ha.example/api/tts_proxy/x.mp3")
        self.assertEqual((r.outcome, r.restored), ("finished", True))
        dev.media_tls_error = "cert_untrusted"
        r = await orchestrator(dev).play("https://ha.local:8123/api/tts_proxy/x.mp3")
        self.assertEqual((r.outcome, r.restored, r.error), ("error", True, "tls cert_untrusted"))
        self.assertEqual((dev.active, dev.station, dev.radio_state), ("radio", 5, "playing"))

    async def test_rejected_media_restores_and_raises(self) -> None:
        dev = FakeDevice()
        dev.https_refused = True  # MAIN 2.0.12
        dev.play_station(5)
        with self.assertRaises(MediaRejectedError) as cm:
            await orchestrator(dev).play("https://ha.local/x.mp3")
        self.assertEqual((cm.exception.code, cm.exception.restored), ("tls_unverified", True))
        self.assertEqual((dev.active, dev.station), ("radio", 5))

    async def test_newer_media_inherits_the_saved_state(self) -> None:
        dev = FakeDevice()
        dev.play_station(9)
        dev.media_len = 10
        o = orchestrator(dev)
        first = asyncio.create_task(o.play(URL, title="1"))
        while dev.ha["mediaId"] < 1:
            await asyncio.sleep(0)
        second = await o.play(URL, title="2")  # HA is active now: would save "home_assistant"
        r1 = await first
        self.assertEqual(r1.outcome, "replaced")
        self.assertEqual((second.outcome, second.restored, second.media_id), ("finished", True, 2))
        self.assertEqual((dev.active, dev.station), ("radio", 9))
        self.assertEqual(len([c for c in dev.calls if c == ("source", "radio")]), 1)
        self.assertFalse(o.busy)

    async def test_bluetooth_comes_back_as_the_source(self) -> None:
        dev = FakeDevice()
        dev.active = "bluetooth"
        dev.bt_playing = True
        r = await orchestrator(dev).play(URL)
        self.assertTrue(r.restored)
        self.assertEqual(dev.active, "bluetooth")
        self.assertFalse(
            [c for c in dev.calls if c[0] == "playback"]
        )  # the phone keeps its own state

    async def test_stale_model_after_a_source_change_is_settled_first(self) -> None:
        # select_source(radio) + play_media in one automation: the WS update is not in yet
        dev = FakeDevice()
        dev.active = "home_assistant"
        dev.lag_model = dev.model()
        dev.play_station(4)
        dev.lag_ticks = 2
        r = await orchestrator(dev).play(URL)
        self.assertEqual((r.outcome, r.restored), ("finished", True))
        self.assertEqual((dev.active, dev.station, dev.radio_state), ("radio", 4, "playing"))
        self.assertEqual(
            [c for c in dev.calls if c[0] == "source"],
            [("source", "home_assistant"), ("source", "radio")],
        )

    async def test_source_not_active_after_the_switch_is_retried_once(self) -> None:
        dev = FakeDevice()
        dev.play_station(6)
        dev.steal_once = True
        r = await orchestrator(dev).play(URL)
        self.assertEqual((r.outcome, r.media_id), ("finished", 1))
        self.assertEqual(len([c for c in dev.calls if c[0] == "media"]), 2)
        self.assertEqual(dev.active, "radio")

    async def test_timeout_restores(self) -> None:
        dev = FakeDevice()
        dev.play_station(2)
        dev.media_len = 1000
        r = await orchestrator(dev).play(URL)
        self.assertEqual((r.outcome, r.restored), ("timeout", True))
        self.assertEqual(dev.active, "radio")


if __name__ == "__main__":
    unittest.main()
