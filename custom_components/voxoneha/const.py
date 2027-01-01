"""Constants for the VoxOne integration (VoxOne GEN2, API voxone.v2)."""

from __future__ import annotations

from homeassistant.const import Platform

DOMAIN = "voxoneha"
MANUFACTURER = "VoxOne"
MODEL = "VoxOne GEN2"

PLATFORMS: list[Platform] = [
    Platform.MEDIA_PLAYER,
    Platform.SENSOR,
    Platform.SELECT,
]

# MAIN firmware needed for this integration (the Home Assistant source, POST /api/v2/ha/media).
MIN_FIRMWARE = (2, 0, 12)

DEFAULT_PORT = 80
API = "voxone.v2"
WS_PATH = "/api/v2/ws"
WS_PROTOCOL = "voxone.v2"
SESSION_COOKIE = "vx_session"
PATH_SESSION = "/api/v2/auth/session"
PATH_LOGIN = "/api/v2/auth/login"
PATH_SYSTEM = "/api/v2/system"
PATH_SOURCES = "/api/v2/sources"
PATH_PLAYBACK = "/api/v2/playback"
PATH_STATIONS = "/api/v2/stations"
PATH_HA_MEDIA = "/api/v2/ha/media"

SOURCE_RADIO = "radio"
SOURCE_BLUETOOTH = "bluetooth"
SOURCE_HA = "home_assistant"

REQUEST_TIMEOUT = 10  # s, one REST call (the device KDF on login takes ~0.5 s)
CONNECT_TIMEOUT = 15  # s, setup: login + first snapshot
WS_SILENCE_S = 45  # s without any server frame (server pings every 20 s): the stream is gone
RECONNECT_BACKOFF = (1, 2, 5, 10, 20, 30, 60)  # s
SETUP_REQUIRED_RETRY_S = 300  # s between attempts while the device has no account

# Orchestration of HA media (integration only; the firmware never switches by itself).
SWITCH_TIMEOUT_S = 8  # s for the device to report the HA source active
MEDIA_MAX_S = 1800  # s, longest media waited for before restoring anyway
RESTORE_VERIFY_S = 6  # s to see the radio playing again after the switch back

CONF_HOST = "host"
CONF_PORT = "port"
CONF_PASSWORD = "password"
CONF_NAME = "name"
