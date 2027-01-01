"""Runtime objects of one VoxOne config entry."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field

from homeassistant.config_entries import ConfigEntry

from .api import VoxOneApi
from .client import VoxOneStream
from .orchestrator import MediaOrchestrator
from .protocol import StateModel


@dataclass
class VoxOneHub:
    """REST client + state stream + orchestration; entities listen for changes."""

    api: VoxOneApi
    stream: VoxOneStream
    name: str
    orchestrator: MediaOrchestrator = field(init=False)
    _listeners: list[Callable[[], None]] = field(default_factory=list)
    _changed: asyncio.Event = field(default_factory=asyncio.Event)

    def __post_init__(self) -> None:
        self.stream.on_update = self._notify
        self.stream.on_connection = lambda _on: self._notify()
        self.orchestrator = MediaOrchestrator(self.api, lambda: self.stream.model, self.wait_change)

    @property
    def model(self) -> StateModel:
        return self.stream.model

    @property
    def available(self) -> bool:
        return self.stream.connected

    def _notify(self) -> None:
        self._changed.set()
        for cb in list(self._listeners):
            cb()

    def add_listener(self, cb: Callable[[], None]) -> Callable[[], None]:
        self._listeners.append(cb)

        def remove() -> None:
            if cb in self._listeners:
                self._listeners.remove(cb)

        return remove

    async def wait_change(self, seconds: float) -> None:
        """Returns after the next state change or the timeout."""
        self._changed.clear()
        try:
            async with asyncio.timeout(seconds):
                await self._changed.wait()
        except TimeoutError:
            pass


type VoxOneConfigEntry = ConfigEntry[VoxOneHub]
