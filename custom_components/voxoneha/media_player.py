"""VoxOne media player (GEN2): the device's real state, per source.

State: SOFT_STANDBY -> off; radio: playing / buffering (connecting, retrying, waiting for the
network) / idle; VoxOneBT: playing / paused / idle (the phone's state); Home Assistant: playing
/ buffering / idle. Features follow the active source and the output mode: PAUSE only for
VoxOneBT (radio and HA media have no real pause: STOP), NEXT/PREVIOUS only for the radio (the
device moves its selection, the integration confirms it), volume and mute not in LINE.

Commands (REST, MAIN ``docs/GEN2_API.md``): play / stop / pause / next+confirm / volume / mute /
standby through ``POST /api/v2/playback``; source through ``PUT /api/v2/sources``; media from
Home Assistant (``play_media`` with a URL, also ``announce``) through the orchestration in
orchestrator.py; a station (``play_media`` with content type ``channel``, or the media browser)
through ``play`` + ``stationId``. ``media_player.play`` without new media is a plain PLAY.
"""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.components import media_source
from homeassistant.components.media_player import (
    ATTR_MEDIA_ANNOUNCE,
    ATTR_MEDIA_EXTRA,
    BrowseMedia,
    MediaClass,
    MediaPlayerEntity,
    MediaPlayerEntityFeature,
    MediaPlayerState,
    MediaType,
    async_process_play_media_url,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import SOURCE_BLUETOOTH, SOURCE_HA, SOURCE_RADIO
from .entity import VoxOneEntity
from .exceptions import VoxOneApiError, VoxOneError
from .models import VoxOneConfigEntry, VoxOneHub
from .orchestrator import MediaRejectedError

_LOGGER = logging.getLogger(__name__)

STATION_PREFIX = "voxone://station/"

F = MediaPlayerEntityFeature
BASE_FEATURES = F.PLAY | F.STOP | F.PLAY_MEDIA | F.BROWSE_MEDIA | F.SELECT_SOURCE | F.MEDIA_ANNOUNCE
LEVEL_FEATURES = F.VOLUME_SET | F.VOLUME_STEP | F.VOLUME_MUTE

REJECTED = {
    "tls_unverified": "this VoxOne firmware (2.0.12) plays only http:// media; update it to 2.0.13 "
    "or newer (verified https://) or set an http internal URL for Home Assistant",
    "url_userinfo": "the media URL must not contain a user name or password",
    "invalid_url": "the media URL is not valid for VoxOne (http:// or https://, up to 768 bytes)",
    "invalid_text": "the media metadata is too long or contains control characters",
    "source_not_active": "the Home Assistant source is not active on VoxOne",
}


async def async_setup_entry(
    hass: HomeAssistant, entry: VoxOneConfigEntry, add: AddEntitiesCallback
) -> None:
    add([VoxOneMediaPlayer(entry.runtime_data, entry)])


def _text(v: Any) -> str | None:
    return v if isinstance(v, str) and v.strip() else None


class VoxOneMediaPlayer(VoxOneEntity, MediaPlayerEntity):
    _attr_name = None
    _attr_translation_key = "voxone"

    def __init__(self, hub: VoxOneHub, entry: VoxOneConfigEntry) -> None:
        super().__init__(hub, entry, "media_player")

    # ---- state ----

    @property
    def _source(self) -> str:
        return self.hub.model.active_source

    @property
    def state(self) -> MediaPlayerState | None:
        m = self.hub.model
        if m.standby:
            return MediaPlayerState.OFF
        src = self._source
        if src == SOURCE_BLUETOOTH:
            bt = m.bluetooth or {}
            return {"playing": MediaPlayerState.PLAYING, "paused": MediaPlayerState.PAUSED}.get(
                bt.get("state"), MediaPlayerState.IDLE
            )
        if src == SOURCE_HA:
            ha = m.ha or {}
            return {
                "playing": MediaPlayerState.PLAYING,
                "connecting": MediaPlayerState.BUFFERING,
            }.get(ha.get("state"), MediaPlayerState.IDLE)
        state = m.audio.get("state")
        if state == "playing":
            return MediaPlayerState.PLAYING
        if state in ("connecting", "retrying", "waiting_network"):
            return MediaPlayerState.BUFFERING
        return MediaPlayerState.IDLE

    @property
    def supported_features(self) -> MediaPlayerEntityFeature:
        m = self.hub.model
        f = BASE_FEATURES
        if m.level.get("volumeAdjustable") is True:
            f |= LEVEL_FEATURES  # not in LINE (fixed output level)
        if self._source == SOURCE_BLUETOOTH:
            f |= F.PAUSE
        if self._source == SOURCE_RADIO:
            f |= F.NEXT_TRACK | F.PREVIOUS_TRACK
        if m.power is not None:
            f |= F.TURN_ON | F.TURN_OFF
        return f

    @property
    def volume_level(self) -> float | None:
        v = self.hub.model.level.get("volume")
        return v / 100 if isinstance(v, int) else None

    @property
    def is_volume_muted(self) -> bool | None:
        muted = self.hub.model.level.get("muted")
        return muted if isinstance(muted, bool) else None

    @property
    def source_list(self) -> list[str]:
        return [name for _id, name in self.hub.model.available_sources]

    @property
    def source(self) -> str | None:
        for sid, name in self.hub.model.available_sources:
            if sid == self._source:
                return name
        return None

    @property
    def media_content_type(self) -> MediaType | str | None:
        src = self._source
        if src == SOURCE_RADIO:
            return MediaType.CHANNEL
        return MediaType.MUSIC

    @property
    def media_title(self) -> str | None:
        m = self.hub.model
        src = self._source
        if src == SOURCE_BLUETOOTH:
            return _text((m.bluetooth or {}).get("title"))
        if src == SOURCE_HA:
            return _text((m.ha or {}).get("title"))
        if m.audio.get("state") in ("playing", "connecting", "retrying"):
            return _text(m.audio.get("title")) or _text(m.audio.get("stationName"))
        return None

    @property
    def media_artist(self) -> str | None:
        m = self.hub.model
        if self._source == SOURCE_BLUETOOTH:
            return _text((m.bluetooth or {}).get("artist"))
        if self._source == SOURCE_HA:
            return _text((m.ha or {}).get("artist"))
        return None

    @property
    def media_album_name(self) -> str | None:
        m = self.hub.model
        if self._source == SOURCE_BLUETOOTH:
            return _text((m.bluetooth or {}).get("album"))
        if self._source == SOURCE_HA:
            return _text((m.ha or {}).get("album"))
        return None

    @property
    def media_channel(self) -> str | None:
        if self._source == SOURCE_RADIO:
            return _text(self.hub.model.audio.get("stationName"))
        return None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        m = self.hub.model
        attrs: dict[str, Any] = {"voxone_source": self._source}
        if self._source == SOURCE_RADIO:
            attrs["station_id"] = m.audio.get("stationId")
            if m.audio.get("state") == "error":
                attrs["error"] = m.audio.get("error")
        if self._source == SOURCE_HA and m.ha:
            attrs["ha_state"] = m.ha.get("state")
            attrs["media_id"] = m.ha.get("mediaId")
            if m.ha.get("state") == "error":
                attrs["error"] = m.ha.get("error")
        if m.level.get("outputMode") == "line":
            attrs["output_mode"] = "line"
        return attrs

    # ---- commands ----

    async def _playback(self, action: str, **fields: Any) -> dict[str, Any]:
        try:
            return await self.hub.api.playback(action, **fields)
        except VoxOneApiError as err:
            if err.code == "no_media":
                raise ServiceValidationError(
                    f"VoxOne: nothing to play ({err.reason or self._source})"
                ) from None
            if err.code == "unsupported_for_source":
                raise ServiceValidationError(
                    f"VoxOne: not supported by the source {err.reason or self._source}"
                ) from None
            if err.code == "unsupported_in_output_mode":
                raise ServiceValidationError(
                    "VoxOne: volume and mute are off in LINE mode"
                ) from None
            raise HomeAssistantError(f"VoxOne: {err.code}") from None
        except VoxOneError as err:
            raise HomeAssistantError(f"VoxOne: {err}") from None

    async def async_media_play(self) -> None:
        await self._playback(
            "play"
        )  # plain PLAY: radio resumes, BT AVRCP, HA: no_media unless live

    async def async_media_stop(self) -> None:
        await self._playback("stop")

    async def async_media_pause(self) -> None:
        await self._playback("pause")

    async def async_media_next_track(self) -> None:
        await self._playback("next")  # the device only moves its selection ...
        await self._playback("confirm")  # ... and plays it on confirmation

    async def async_media_previous_track(self) -> None:
        await self._playback("previous")
        await self._playback("confirm")

    async def async_set_volume_level(self, volume: float) -> None:
        await self._playback("volume", volume=max(0, min(100, round(volume * 100))))

    async def async_volume_up(self) -> None:
        v = self.hub.model.level.get("volume")
        await self.async_set_volume_level(((v if isinstance(v, int) else 0) + 5) / 100)

    async def async_volume_down(self) -> None:
        v = self.hub.model.level.get("volume")
        await self.async_set_volume_level(((v if isinstance(v, int) else 0) - 5) / 100)

    async def async_mute_volume(self, mute: bool) -> None:
        await self._playback("mute", muted=mute)

    async def async_turn_off(self) -> None:
        await self._playback("standby")

    async def async_turn_on(self) -> None:
        await self._playback(
            "play"
        )  # waking is an explicit play (the device has no wake without it)

    async def async_select_source(self, source: str) -> None:
        for sid, name in self.hub.model.available_sources:
            if source in (name, sid):
                try:
                    await self.hub.api.select_source(sid)
                except VoxOneApiError as err:
                    raise HomeAssistantError(f"VoxOne: {err.code}") from None
                return
        raise ServiceValidationError(f"VoxOne: unknown source {source}")

    async def async_play_media(
        self, media_type: MediaType | str, media_id: str, **kwargs: Any
    ) -> None:
        if (
            media_id.startswith(STATION_PREFIX)
            or media_type == MediaType.CHANNEL
            and media_id.isdigit()
        ):
            sid = media_id.removeprefix(STATION_PREFIX)
            if not sid.isdigit():
                raise ServiceValidationError("VoxOne: invalid station id")
            if self._source != SOURCE_RADIO:
                try:
                    await self.hub.api.select_source(SOURCE_RADIO)
                except VoxOneApiError as err:
                    raise HomeAssistantError(f"VoxOne: {err.code}") from None
            await self._playback("play", stationId=int(sid))
            return
        if self.hub.model.ha is None:
            raise HomeAssistantError(
                "VoxOne: this firmware has no Home Assistant source (needs MAIN 2.0.12)"
            )
        mime: str | None = None
        if media_source.is_media_source_id(media_id):
            item = await media_source.async_resolve_media(self.hass, media_id, self.entity_id)
            media_id = item.url
            mime = item.mime_type
        url = async_process_play_media_url(self.hass, media_id)
        extra = kwargs.get(ATTR_MEDIA_EXTRA) or {}
        meta = extra.get("metadata") if isinstance(extra.get("metadata"), dict) else {}
        title = _text(extra.get("title")) or _text(meta.get("title"))
        artist = _text(meta.get("artist"))
        album = _text(meta.get("albumName")) or _text(meta.get("album"))
        if kwargs.get(ATTR_MEDIA_ANNOUNCE) and not title:
            title = "Home Assistant"
        try:
            result = await self.hub.orchestrator.play(
                url, title=title, artist=artist, album=album, content_type=mime
            )
        except MediaRejectedError as err:
            raise HomeAssistantError(f"VoxOne: {REJECTED.get(err.code, err.code)}") from None
        except VoxOneError as err:
            raise HomeAssistantError(f"VoxOne: {err}") from None
        if result.outcome == "error":
            raise HomeAssistantError(f"VoxOne could not play the media ({result.error or 'error'})")

    async def async_browse_media(
        self, media_content_type: MediaType | str | None = None, media_content_id: str | None = None
    ) -> BrowseMedia:
        if media_content_id and media_source.is_media_source_id(media_content_id):
            return await media_source.async_browse_media(
                self.hass,
                media_content_id,
                content_filter=lambda i: i.media_content_type.startswith("audio/"),
            )
        try:
            stations = await self.hub.api.stations()
        except VoxOneError as err:
            raise HomeAssistantError(f"VoxOne: {err}") from None
        children = [
            BrowseMedia(
                media_class=MediaClass.CHANNEL,
                media_content_id=f"{STATION_PREFIX}{s['id']}",
                media_content_type=MediaType.CHANNEL,
                title=s["name"],
                can_play=True,
                can_expand=False,
            )
            for s in stations
        ]
        root = BrowseMedia(
            media_class=MediaClass.DIRECTORY,
            media_content_id="voxone://stations",
            media_content_type="voxone_stations",
            title="VoxOne",
            can_play=False,
            can_expand=True,
            children=children,
            children_media_class=MediaClass.CHANNEL,
        )
        try:
            local = await media_source.async_browse_media(
                self.hass, None, content_filter=lambda i: i.media_content_type.startswith("audio/")
            )
            root.children.append(local)
        except Exception:  # noqa: BLE001 - media_source not set up: stations only
            pass
        return root
