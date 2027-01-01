"""Media handed over by Home Assistant, played through the device's plain Home Assistant source.

All automation lives here, in the integration; the firmware only offers a source that plays a
URL while it is active and reports its state (MAIN 2.0.12, ``POST /api/v2/ha/media``). No
Home Assistant imports: unit-tested with fakes (tests/test_orchestrator.py).

``play`` (HA ``play_media`` with a URL, also ``announce``):
0. Settle: the WS model may lag a command sent just before (e.g. ``select_source`` and then
   ``play_media`` in one automation). The authoritative ``GET /api/v2/sources`` is read first;
   when it disagrees with the model (or a switch is in progress) the run waits until the model
   catches up (SWITCH_TIMEOUT_S), so the saved state and the switch decision are current.
1. Save the previous state: the active source, the radio's play intent (playing / on the way)
   and its station, whether VoxOneBT played. A run that starts while another one is still
   waiting inherits the first run's saved state (the later media replaces the earlier one;
   the return goes to what played before the first).
2. Select the Home Assistant source (``PUT /api/v2/sources``) unless it is active; wait until the
   device reports it active and not switching.
3. Send the URL and the metadata as separate fields. A 409 ``source_not_active`` (the source
   changed between the switch and the POST) selects the source again and retries once.
4. Wait for the end of this media (``mediaId``): ``finished``, ``error``, or MEDIA_MAX_S.
   The wait ends without a restore when the user took over: another source selected, STOP
   (the media went ``idle``), SOFT_STANDBY, or newer media replaced it.
5. Restore (only after ``finished`` / ``error`` / timeout, only if the source was not HA before):
   select the previous source. The device resumes the radio by itself when it played before the
   switch (the same last station); if it does not show that station live within
   RESTORE_VERIFY_S, it is started explicitly. A radio that was stopped stays stopped. VoxOneBT:
   only the source (the phone keeps its own play/pause).
   If the source was already HA before, it just stays (idle / finished).
A failure to hand over the media (e.g. 400 url_userinfo; 400 tls_unverified from MAIN 2.0.12 for
https://) restores at once and is raised.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Protocol

from .const import (
    MEDIA_MAX_S,
    RESTORE_VERIFY_S,
    SOURCE_BLUETOOTH,
    SOURCE_HA,
    SOURCE_RADIO,
    SWITCH_TIMEOUT_S,
)
from .exceptions import VoxOneApiError, VoxOneError
from .protocol import StateModel, radio_live

_LOGGER = logging.getLogger(__name__)


class Api(Protocol):
    async def select_source(self, source: str) -> dict[str, Any]: ...
    async def ha_media(self, url: str, **kw: Any) -> dict[str, Any]: ...
    async def playback(self, action: str, **fields: Any) -> dict[str, Any]: ...
    async def sources(self) -> dict[str, Any]: ...


@dataclass(frozen=True)
class Saved:
    source: str
    radio_playing: bool
    station_id: int | None
    bt_playing: bool


@dataclass
class Result:
    outcome: (
        str  # finished | error | timeout | user_source | user_stop | standby | replaced | rejected
    )
    restored: bool
    media_id: int | None = None
    error: str | None = None


def save_state(model: StateModel) -> Saved:
    audio = model.audio
    station = audio.get("stationId")
    if not isinstance(station, int):
        station = audio.get("lastStationId")
    bt = model.bluetooth or {}
    return Saved(
        source=model.active_source,
        radio_playing=radio_live(model),
        station_id=station if isinstance(station, int) else None,
        bt_playing=model.active_source == SOURCE_BLUETOOTH and bt.get("playing") is True,
    )


def _error_text(ha: dict[str, Any]) -> str | None:
    err = ha.get("error")
    if not isinstance(err, str):
        return None
    status = ha.get("httpStatus")
    if isinstance(status, int) and status > 0:
        return f"{err} {status}"
    tls = ha.get("tlsError")  # MAIN >= 2.0.13: why a https:// certificate was refused
    return f"{err} {tls}" if isinstance(tls, str) and tls else err


class MediaOrchestrator:
    def __init__(
        self,
        api: Api,
        model: Callable[[], StateModel],
        wait_change: Callable[[float], Awaitable[None]],
        *,
        clock: Callable[[], float] = time.monotonic,
        switch_timeout: float = SWITCH_TIMEOUT_S,
        media_max: float = MEDIA_MAX_S,
        restore_verify: float = RESTORE_VERIFY_S,
    ) -> None:
        self._api = api
        self._model = model
        self._wait_change = wait_change
        self._clock = clock
        self._switch_timeout = switch_timeout
        self._media_max = media_max
        self._restore_verify = restore_verify
        self._run_id = 0
        self._saved: Saved | None = None  # of the run in progress (inherited by a newer run)

    @property
    def busy(self) -> bool:
        return self._saved is not None

    async def _until(self, pred: Callable[[StateModel], bool], seconds: float) -> bool:
        end = self._clock() + seconds
        while True:
            if pred(self._model()):
                return True
            left = end - self._clock()
            if left <= 0:
                return False
            await self._wait_change(min(left, 1.0))

    async def _select(self, source: str) -> None:
        """PUT the source; a short switch in progress (409 source_busy) is retried."""
        for _ in range(10):
            try:
                await self._api.select_source(source)
                return
            except VoxOneApiError as err:
                if err.code != "source_busy":
                    raise
                await asyncio.sleep(err.retry_after or 0.5)
        raise VoxOneError("source switch stayed busy")

    async def _settle(self) -> None:
        """Wait until the model shows the source the device reports over REST right now."""
        try:
            rest = await self._api.sources()
        except VoxOneError as err:
            _LOGGER.debug("VoxOne: sources not read before media (%s)", type(err).__name__)
            return
        active = rest.get("active") if isinstance(rest, dict) else None
        if not isinstance(active, str):
            return
        await self._until(
            lambda m: m.active_source == active and not m.switching, self._switch_timeout
        )

    async def _switch_to_ha(self) -> bool:
        if self._model().active_source != SOURCE_HA:
            await self._select(SOURCE_HA)
        return await self._until(
            lambda m: m.active_source == SOURCE_HA and not m.switching, self._switch_timeout
        )

    async def play(
        self,
        url: str,
        *,
        title: str | None = None,
        artist: str | None = None,
        album: str | None = None,
        content_type: str | None = None,
    ) -> Result:
        self._run_id += 1
        run = self._run_id
        if self._saved is None:
            await self._settle()
        saved = self._saved if self._saved is not None else save_state(self._model())
        self._saved = saved
        try:
            return await self._play(run, saved, url, title, artist, album, content_type)
        finally:
            if self._run_id == run:
                self._saved = None

    async def _play(
        self,
        run: int,
        saved: Saved,
        url: str,
        title: str | None,
        artist: str | None,
        album: str | None,
        content_type: str | None,
    ) -> Result:
        r: dict[str, Any] | None = None
        for attempt in range(2):
            if not await self._switch_to_ha():
                await self._restore(saved)
                raise VoxOneError("the device did not switch to the Home Assistant source")
            try:
                r = await self._api.ha_media(
                    url, title=title, artist=artist, album=album, content_type=content_type
                )
                break
            except VoxOneApiError as err:
                if err.code == "source_not_active" and attempt == 0:
                    await self._settle()
                    continue
                restored = await self._restore(saved)
                _LOGGER.warning("VoxOne media rejected: %s", err.code)
                raise MediaRejectedError(err.code, restored) from None
        media_id = r.get("mediaId") if isinstance(r, dict) else None
        outcome, err = await self._wait_end(run, media_id, self._clock())
        if outcome in ("finished", "error", "timeout"):
            restored = await self._restore(saved)
        else:
            restored = False
        _LOGGER.debug("VoxOne media %s ended: %s (restored=%s)", media_id, outcome, restored)
        return Result(
            outcome,
            restored,
            media_id if isinstance(media_id, int) else None,
            err,
        )

    async def _wait_end(self, run: int, media_id: Any, started: float) -> tuple[str, str | None]:
        """(outcome, error); the error is read here: leaving HA afterwards resets its state."""
        end = started + self._media_max
        seen_live = False
        while True:
            if run != self._run_id:
                return "replaced", None
            m = self._model()
            ha = m.ha or {}
            if m.standby:
                return "standby", None
            if m.active_source != SOURCE_HA:
                return "user_source", None
            mid = ha.get("mediaId")
            state = ha.get("state")
            if isinstance(mid, int) and isinstance(media_id, int) and mid > media_id:
                return "replaced", None
            if mid == media_id:
                if state in ("connecting", "playing"):
                    seen_live = True
                elif state == "finished":
                    return "finished", None
                elif state == "error":
                    return "error", _error_text(ha)
                elif state == "idle" and (seen_live or self._clock() - started > 3):
                    return "user_stop", None  # STOP on the device / WWW / HA media_stop
            left = end - self._clock()
            if left <= 0:
                return "timeout", None
            await self._wait_change(min(left, 1.0))

    async def _restore(self, saved: Saved) -> bool:
        """Back to what played before; False when nothing was restored."""
        m = self._model()
        if saved.source == SOURCE_HA or m.standby or m.active_source != SOURCE_HA:
            return False
        try:
            await self._select(saved.source)
            if (
                saved.source == SOURCE_RADIO
                and saved.radio_playing
                and saved.station_id is not None
            ):
                sid = saved.station_id

                def back(model: StateModel) -> bool:
                    a = model.audio
                    return (
                        model.active_source == SOURCE_RADIO
                        and a.get("stationId") == sid
                        and a.get("state") in ("playing", "connecting")
                    )

                if not await self._until(back, self._restore_verify):
                    await self._api.playback("play", stationId=sid)
        except VoxOneError as err:
            _LOGGER.warning("VoxOne: restoring the previous source failed (%s)", type(err).__name__)
            return False
        return True


class MediaRejectedError(VoxOneError):
    """The device refused the media (code from the API, e.g. url_userinfo)."""

    def __init__(self, code: str, restored: bool) -> None:
        super().__init__(code)
        self.code = code
        self.restored = restored
