"""VoxOne GEN2 state stream (``voxone.v2``, protocol 1) parser and state model.

Pure Python (no Home Assistant imports): the WebSocket client feeds every text message into
``StateModel.apply``; entities read the sections through the helper properties.

Protocol (MAIN ``docs/GEN2_API.md``, "WebSocket: kanał stanu"):
- ``hello`` (seq 1) with ``protocol`` 1 and ``api`` ``voxone.v2``;
- ``snapshot`` (seq 2): the full state of every section and their ``rev``;
- ``update``: one whole section with its new ``rev``;
- ``pong``: answer to a client ``ping``.
``seq`` counts every server message of one connection from 1 without gaps: a gap means a lost
message, the client asks for a ``resync`` (new snapshot). ``rev`` only grows per section: an
older or equal rev is stale and dropped.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

API = "voxone.v2"
PROTOCOL = 1

# apply() results
APPLIED = "applied"  # state changed
IGNORED = "ignored"  # valid, nothing to change (pong, stale rev, hello)
RESYNC = "resync"  # seq gap or update before a snapshot: ask for a new snapshot
INVALID = "invalid"  # not a message of this protocol: reconnect


class ProtocolError(Exception):
    """The peer does not speak voxone.v2 protocol 1."""


@dataclass
class StateModel:
    """Mirror of the device state built from one WebSocket connection."""

    sections: dict[str, Any] = field(default_factory=dict)
    revs: dict[str, int] = field(default_factory=dict)
    seq: int = 0
    hello: dict[str, Any] | None = None
    synced: bool = False  # a snapshot was applied on this connection

    def reset(self) -> None:
        """New connection: seq starts again; the last known sections stay until the snapshot."""
        self.seq = 0
        self.hello = None
        self.synced = False

    def apply(self, raw: str | bytes | dict[str, Any]) -> str:
        """Apply one server message; returns APPLIED, IGNORED, RESYNC or INVALID."""
        if isinstance(raw, dict):
            msg = raw
        else:
            try:
                msg = json.loads(raw)
            except (ValueError, TypeError):
                return INVALID
        if not isinstance(msg, dict):
            return INVALID
        kind = msg.get("type")
        seq = msg.get("seq")
        if not isinstance(kind, str) or not isinstance(seq, int) or isinstance(seq, bool):
            return INVALID
        gap = seq != self.seq + 1
        self.seq = seq
        if kind == "hello":
            if msg.get("protocol") != PROTOCOL or msg.get("api") != API:
                raise ProtocolError("unsupported protocol")
            self.hello = msg
            return IGNORED
        if kind == "snapshot":
            state = msg.get("state")
            revs = msg.get("revs")
            if not isinstance(state, dict) or not isinstance(revs, dict):
                return INVALID
            self.sections = dict(state)
            self.revs = {k: v for k, v in revs.items() if isinstance(v, int)}
            self.synced = True
            return APPLIED
        if kind == "update":
            section = msg.get("section")
            rev = msg.get("rev")
            if not isinstance(section, str) or not isinstance(rev, int) or "data" not in msg:
                return INVALID
            if not self.synced or gap:
                return RESYNC
            if rev <= self.revs.get(section, -1):
                return IGNORED  # stale
            self.revs[section] = rev
            self.sections[section] = msg["data"]
            return APPLIED
        if kind == "pong":
            return RESYNC if gap else IGNORED
        return IGNORED  # a newer server type: ignored, protocol 1 is additive

    # ---- section helpers (never raise on a missing / null section) ----

    def section(self, name: str) -> dict[str, Any]:
        value = self.sections.get(name)
        return value if isinstance(value, dict) else {}

    @property
    def audio(self) -> dict[str, Any]:
        return self.section("audio")

    @property
    def level(self) -> dict[str, Any]:
        return self.section("level")

    @property
    def meter(self) -> dict[str, Any]:
        return self.section("meter")

    @property
    def system(self) -> dict[str, Any]:
        return self.section("system")

    @property
    def sources(self) -> dict[str, Any]:
        return self.section("sources")

    @property
    def active_source(self) -> str:
        active = self.sources.get("active")
        if isinstance(active, str):
            return active
        active = self.audio.get("activeSource")
        return active if isinstance(active, str) else "radio"

    @property
    def switching(self) -> bool:
        return self.sources.get("switching") is True

    @property
    def available_sources(self) -> list[tuple[str, str]]:
        """(id, name) in the device order."""
        out: list[tuple[str, str]] = []
        for item in self.sources.get("available") or []:
            if isinstance(item, dict) and isinstance(item.get("id"), str):
                name = item.get("name")
                out.append((item["id"], name if isinstance(name, str) else item["id"]))
        return out

    @property
    def ha(self) -> dict[str, Any] | None:
        """The Home Assistant source (``None``: firmware without it, < 2.0.12)."""
        value = self.sources.get("homeAssistant")
        return value if isinstance(value, dict) else None

    @property
    def bluetooth(self) -> dict[str, Any] | None:
        value = self.sources.get("bluetooth")
        return value if isinstance(value, dict) else None

    @property
    def power(self) -> str | None:
        power = self.system.get("power")
        if isinstance(power, dict) and isinstance(power.get("state"), str):
            return power["state"]
        return None

    @property
    def standby(self) -> bool:
        return self.power == "standby"

    @property
    def firmware(self) -> str | None:
        fw = self.system.get("firmware")
        return fw if isinstance(fw, str) else None


LIVE_AUDIO = ("playing", "connecting", "retrying", "waiting_network")


def radio_live(model: StateModel) -> bool:
    """The radio plays or is on the way to it (its play intent)."""
    return model.active_source == "radio" and model.audio.get("state") in LIVE_AUDIO


def version_tuple(text: str | None) -> tuple[int, ...]:
    """``"2.0.12"`` -> (2, 0, 12); anything else -> ()."""
    if not text:
        return ()
    parts = text.split(" ")[0].split(".")
    try:
        return tuple(int(p) for p in parts)
    except ValueError:
        return ()
