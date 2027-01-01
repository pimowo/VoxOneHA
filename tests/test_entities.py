"""Entities over a state model: media player state / features per source, LINE, commands,
play_media routing (station vs. HA media through the orchestrator), select and sensors."""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from homeassistant.components.media_player import MediaPlayerEntityFeature as F
from homeassistant.components.media_player import MediaPlayerState, MediaType
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from custom_components.voxoneha.exceptions import VoxOneApiError
from custom_components.voxoneha.media_player import VoxOneMediaPlayer
from custom_components.voxoneha.orchestrator import MediaRejectedError, Result
from custom_components.voxoneha.protocol import StateModel
from custom_components.voxoneha.select import VoxOneSourceSelect
from custom_components.voxoneha.sensor import BitrateSensor, RssiSensor, UptimeSensor

AVAILABLE = [
    {"id": "radio", "name": "Radio internetowe"},
    {"id": "bluetooth", "name": "VoxOneBT"},
    {"id": "home_assistant", "name": "Home Assistant"},
]


def model(source="radio", audio=None, level=None, ha=None, bt=None, power="on"):
    m = StateModel()
    m.sections = {
        "audio": {"state": "idle", "activeSource": source, **(audio or {})},
        "level": {
            "volume": 40,
            "muted": False,
            "volumeAdjustable": True,
            "outputMode": "local",
            **(level or {}),
        },
        "meter": {"bitrate": 128000},
        "sources": {
            "active": source,
            "switching": False,
            "available": AVAILABLE,
            "homeAssistant": {"state": "idle", "mediaId": 0, **(ha or {})},
            "bluetooth": {"state": "ready", "playing": False, **(bt or {})},
        },
        "system": {
            "firmware": "2.0.12",
            "uptimeS": 77,
            "network": {"rssi": -61},
            "power": {"state": power},
        },
    }
    m.synced = True
    return m


class Hub(SimpleNamespace):
    def add_listener(self, cb):
        return lambda: None


def make(cls, m):
    api = SimpleNamespace(
        base_url="http://vox",
        playback=AsyncMock(return_value={}),
        select_source=AsyncMock(return_value={}),
        stations=AsyncMock(return_value=[]),
    )
    hub = Hub(
        model=m,
        api=api,
        available=True,
        orchestrator=SimpleNamespace(play=AsyncMock(return_value=Result("finished", True, 1))),
    )
    entry = SimpleNamespace(unique_id="vox:80", entry_id="e1", title="VoxOne")
    e = cls(hub, entry)
    e.hass = SimpleNamespace()
    e.entity_id = "media_player.voxone"
    return e, hub


class MediaPlayerTest(unittest.IsolatedAsyncioTestCase):
    def test_states_and_features_per_source(self) -> None:
        e, hub = make(
            VoxOneMediaPlayer,
            model(
                audio={
                    "state": "playing",
                    "stationId": 3,
                    "stationName": "Trójka",
                    "title": "Utwór",
                }
            ),
        )
        self.assertEqual(e.state, MediaPlayerState.PLAYING)
        f = e.supported_features
        self.assertTrue(
            f & F.NEXT_TRACK and f & F.PREVIOUS_TRACK and f & F.VOLUME_SET and f & F.VOLUME_MUTE
        )
        self.assertFalse(f & F.PAUSE)  # LIVE radio has no real pause
        self.assertTrue(f & F.TURN_OFF and f & F.MEDIA_ANNOUNCE and f & F.PLAY_MEDIA)
        self.assertEqual(
            (e.media_title, e.media_channel, e.volume_level, e.source),
            ("Utwór", "Trójka", 0.4, "Radio internetowe"),
        )
        self.assertEqual(e.source_list, ["Radio internetowe", "VoxOneBT", "Home Assistant"])
        hub.model = model(audio={"state": "retrying"})
        self.assertEqual(e.state, MediaPlayerState.BUFFERING)
        hub.model = model("bluetooth", bt={"state": "paused", "title": "Z telefonu", "artist": "A"})
        self.assertEqual(e.state, MediaPlayerState.PAUSED)
        self.assertTrue(e.supported_features & F.PAUSE)
        self.assertFalse(e.supported_features & F.NEXT_TRACK)
        self.assertEqual((e.media_title, e.media_artist), ("Z telefonu", "A"))
        hub.model = model(
            "home_assistant",
            ha={"state": "playing", "title": "Dzwonek", "album": "Ogłoszenia", "mediaId": 4},
        )
        self.assertEqual(e.state, MediaPlayerState.PLAYING)
        self.assertFalse(e.supported_features & (F.PAUSE | F.NEXT_TRACK))
        self.assertEqual(
            (e.media_title, e.media_album_name, e.extra_state_attributes["media_id"]),
            ("Dzwonek", "Ogłoszenia", 4),
        )
        hub.model = model("home_assistant", ha={"state": "finished"})
        self.assertEqual(e.state, MediaPlayerState.IDLE)
        hub.model = model("home_assistant", ha={"state": "connecting"})
        self.assertEqual(e.state, MediaPlayerState.BUFFERING)
        hub.model = model(power="standby")
        self.assertEqual(e.state, MediaPlayerState.OFF)

    def test_line_has_no_volume_or_mute(self) -> None:
        e, _ = make(
            VoxOneMediaPlayer, model(level={"volumeAdjustable": False, "outputMode": "line"})
        )
        self.assertFalse(e.supported_features & (F.VOLUME_SET | F.VOLUME_MUTE | F.VOLUME_STEP))
        self.assertEqual(e.extra_state_attributes["output_mode"], "line")

    async def test_commands(self) -> None:
        e, hub = make(VoxOneMediaPlayer, model())
        await e.async_media_play()
        await e.async_media_stop()
        await e.async_set_volume_level(0.333)
        await e.async_mute_volume(True)
        await e.async_media_next_track()
        await e.async_turn_off()
        calls = [
            c.args[0] if not c.kwargs else (c.args[0], c.kwargs)
            for c in hub.api.playback.await_args_list
        ]
        self.assertEqual(
            calls,
            [
                "play",
                "stop",
                ("volume", {"volume": 33}),
                ("mute", {"muted": True}),
                "next",
                "confirm",
                "standby",
            ],
        )
        await e.async_select_source("VoxOneBT")
        hub.api.select_source.assert_awaited_with("bluetooth")
        with self.assertRaises(ServiceValidationError):
            await e.async_select_source("SD")
        hub.api.playback.side_effect = VoxOneApiError(409, "no_media", reason="home_assistant")
        with self.assertRaises(ServiceValidationError):
            await e.async_media_play()
        hub.api.playback.side_effect = VoxOneApiError(
            409, "unsupported_for_source", reason="bluetooth"
        )
        with self.assertRaises(ServiceValidationError):
            await e.async_media_next_track()

    async def test_play_media_routes(self) -> None:
        e, hub = make(VoxOneMediaPlayer, model("bluetooth"))
        await e.async_play_media(MediaType.CHANNEL, "voxone://station/5")
        hub.api.select_source.assert_awaited_with("radio")
        hub.api.playback.assert_awaited_with("play", stationId=5)
        with (
            patch(
                "custom_components.voxoneha.media_player.async_process_play_media_url",
                side_effect=lambda hass, url: url,
            ),
            patch(
                "custom_components.voxoneha.media_player.media_source.is_media_source_id",
                return_value=False,
            ),
        ):
            await e.async_play_media(
                MediaType.MUSIC,
                "http://ha.local/x.mp3",
                announce=True,
                extra={"metadata": {"title": "Dzwonek", "artist": "HA"}},
            )
            hub.orchestrator.play.assert_awaited_with(
                "http://ha.local/x.mp3", title="Dzwonek", artist="HA", album=None, content_type=None
            )
            await e.async_play_media(MediaType.MUSIC, "http://ha.local/y.mp3", announce=True)
            self.assertEqual(hub.orchestrator.play.await_args.kwargs["title"], "Home Assistant")
            hub.orchestrator.play.side_effect = MediaRejectedError("tls_unverified", True)
            with self.assertRaises(HomeAssistantError) as cm:
                await e.async_play_media(MediaType.MUSIC, "https://ha.local/x.mp3")
            self.assertIn("http://", str(cm.exception))
            hub.orchestrator.play.side_effect = None
            hub.orchestrator.play.return_value = Result("error", True, 3, "http_status")
            with self.assertRaises(HomeAssistantError):
                await e.async_play_media(MediaType.MUSIC, "http://ha.local/404.mp3")
            hub.model.sections["sources"]["homeAssistant"] = None  # firmware < 2.0.12
            with self.assertRaises(HomeAssistantError):
                await e.async_play_media(MediaType.MUSIC, "http://ha.local/x.mp3")


class OtherEntitiesTest(unittest.IsolatedAsyncioTestCase):
    async def test_select_and_sensors(self) -> None:
        s, hub = make(VoxOneSourceSelect, model("home_assistant"))
        self.assertEqual(
            (s.options, s.current_option),
            (["radio", "bluetooth", "home_assistant"], "home_assistant"),
        )
        await s.async_select_option("radio")
        hub.api.select_source.assert_awaited_with("radio")
        with self.assertRaises(ServiceValidationError):
            await s.async_select_option("sd")
        r, hub2 = make(RssiSensor, model())
        u, _ = make(UptimeSensor, model())
        b, hub3 = make(BitrateSensor, model())
        self.assertEqual((r.native_value, u.native_value, b.native_value), (-61, 77, None))
        hub3.model = model(audio={"state": "playing"})
        self.assertEqual(b.native_value, 128)


if __name__ == "__main__":
    unittest.main()
