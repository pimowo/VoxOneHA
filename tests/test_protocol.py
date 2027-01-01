"""voxone.v2 state stream parser: hello / snapshot / update, seq gaps, stale revs, helpers."""

from __future__ import annotations

import json
import unittest

from custom_components.voxoneha.protocol import (
    APPLIED,
    IGNORED,
    INVALID,
    RESYNC,
    ProtocolError,
    StateModel,
    radio_live,
    version_tuple,
)

HELLO = {"type": "hello", "seq": 1, "protocol": 1, "api": "voxone.v2", "readOnly": True}


def snapshot(seq=2, **state):
    base = {"audio": {"state": "idle", "activeSource": "radio"}, "sources": None, "system": {}}
    base.update(state)
    return {"type": "snapshot", "seq": seq, "revs": {k: 1 for k in base}, "state": base}


class ProtocolTest(unittest.TestCase):
    def test_hello_snapshot_update(self) -> None:
        m = StateModel()
        self.assertEqual(m.apply(json.dumps(HELLO)), IGNORED)
        self.assertEqual(m.apply(snapshot()), APPLIED)
        self.assertTrue(m.synced)
        up = {
            "type": "update",
            "seq": 3,
            "section": "audio",
            "rev": 2,
            "data": {"state": "playing", "activeSource": "radio", "stationId": 4},
        }
        self.assertEqual(m.apply(up), APPLIED)
        self.assertEqual(m.audio["stationId"], 4)
        self.assertTrue(radio_live(m))
        stale = {**up, "seq": 4, "rev": 2, "data": {"state": "idle"}}
        self.assertEqual(m.apply(stale), IGNORED)
        self.assertEqual(m.audio["state"], "playing")
        self.assertEqual(m.apply({"type": "pong", "seq": 5}), IGNORED)
        self.assertEqual(m.apply({"type": "future", "seq": 6}), IGNORED)  # additive protocol

    def test_gap_and_update_before_snapshot_ask_for_resync(self) -> None:
        m = StateModel()
        m.apply(HELLO)
        self.assertEqual(
            m.apply({"type": "update", "seq": 2, "section": "audio", "rev": 5, "data": {}}), RESYNC
        )
        m.apply(snapshot(seq=3))
        gap = {"type": "update", "seq": 7, "section": "audio", "rev": 9, "data": {"state": "error"}}
        self.assertEqual(m.apply(gap), RESYNC)
        self.assertEqual(m.audio["state"], "idle")
        self.assertEqual(m.apply(snapshot(seq=8, audio={"state": "error"})), APPLIED)
        self.assertEqual(m.audio["state"], "error")

    def test_invalid_and_foreign_protocol(self) -> None:
        m = StateModel()
        for raw in (
            "not json",
            "[]",
            json.dumps({"seq": 1}),
            json.dumps({"type": "x"}),
            json.dumps({"type": "hello", "seq": True}),
        ):
            self.assertEqual(m.apply(raw), INVALID, raw)
        with self.assertRaises(ProtocolError):
            StateModel().apply({"type": "hello", "seq": 1, "protocol": 2, "api": "voxone.v2"})
        with self.assertRaises(ProtocolError):
            StateModel().apply({"type": "hello", "seq": 1, "protocol": 1, "api": "voxone.v1"})
        m2 = StateModel()
        m2.apply(HELLO)
        self.assertEqual(m2.apply({"type": "snapshot", "seq": 2, "revs": [], "state": {}}), INVALID)
        self.assertEqual(m2.apply({"type": "update", "seq": 3, "section": "a", "rev": 1}), INVALID)

    def test_reset_keeps_state_until_the_new_snapshot(self) -> None:
        m = StateModel()
        m.apply(HELLO)
        m.apply(snapshot(audio={"state": "playing", "activeSource": "radio"}))
        m.reset()
        self.assertFalse(m.synced)
        self.assertEqual(m.audio["state"], "playing")
        self.assertEqual(m.apply(HELLO), IGNORED)  # seq 1 again on a new connection

    def test_helpers(self) -> None:
        m = StateModel()
        self.assertEqual(m.active_source, "radio")
        self.assertIsNone(m.ha)
        self.assertEqual(m.available_sources, [])
        m.apply(HELLO)
        m.apply(
            snapshot(
                sources={
                    "active": "home_assistant",
                    "switching": True,
                    "available": [
                        {"id": "radio", "name": "Radio internetowe"},
                        {"id": "home_assistant", "name": "Home Assistant"},
                        {"x": 1},
                    ],
                    "homeAssistant": {"state": "idle", "mediaId": 0},
                    "bluetooth": None,
                },
                system={"firmware": "2.0.12", "power": {"state": "standby"}},
            )
        )
        self.assertEqual(m.active_source, "home_assistant")
        self.assertTrue(m.switching)
        self.assertEqual([i for i, _ in m.available_sources], ["radio", "home_assistant"])
        self.assertEqual(m.ha["state"], "idle")
        self.assertIsNone(m.bluetooth)
        self.assertTrue(m.standby)
        self.assertEqual(version_tuple(m.firmware), (2, 0, 12))
        self.assertEqual(version_tuple("2.0.12 (abc)"), (2, 0, 12))
        self.assertEqual(version_tuple("x"), ())
        self.assertFalse(radio_live(m))


if __name__ == "__main__":
    unittest.main()
