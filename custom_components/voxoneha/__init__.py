"""VoxOne GEN2 integration (MAIN firmware >= 2.0.12, API voxone.v2).

Local push: REST ``/api/v2`` for commands (session cookie + CSRF), the read-only WebSocket
``/api/v2/ws`` for the state. No MQTT. The password stays in the config entry only.
"""

from __future__ import annotations

import logging

import aiohttp
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers.aiohttp_client import async_create_clientsession

from .api import VoxOneApi
from .client import VoxOneStream
from .const import (
    CONF_HOST,
    CONF_PASSWORD,
    CONF_PORT,
    CONNECT_TIMEOUT,
    DEFAULT_PORT,
    MIN_FIRMWARE,
    PLATFORMS,
)
from .exceptions import (
    VoxOneAuthError,
    VoxOneError,
    VoxOneRateLimitedError,
    VoxOneSetupRequiredError,
)
from .models import VoxOneConfigEntry, VoxOneHub
from .protocol import version_tuple

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(hass: HomeAssistant, entry: VoxOneConfigEntry) -> bool:
    # Own session without a cookie jar: the session cookie is kept in VoxOneApi only.
    session = async_create_clientsession(hass, cookie_jar=aiohttp.DummyCookieJar())
    api = VoxOneApi(
        session,
        entry.data[CONF_HOST],
        entry.data.get(CONF_PORT, DEFAULT_PORT),
        entry.data.get(CONF_PASSWORD),
    )
    try:
        await api.login()
    except VoxOneAuthError as err:
        raise ConfigEntryAuthFailed("VoxOne rejected the password") from err
    except (VoxOneSetupRequiredError, VoxOneRateLimitedError) as err:
        raise ConfigEntryNotReady(str(err)) from err
    except VoxOneError as err:
        raise ConfigEntryNotReady(f"Cannot reach VoxOne at {api.host}") from err

    stream = VoxOneStream(api, session)
    hub = VoxOneHub(api, stream, entry.title)
    stream.on_auth_failed = lambda: entry.async_start_reauth(hass)
    await stream.start()
    try:
        await stream.wait_synced(CONNECT_TIMEOUT)
    except TimeoutError as err:
        await stream.stop()
        raise ConfigEntryNotReady(
            f"No state from VoxOne at {api.host} ({stream.last_error})"
        ) from err
    fw = version_tuple(hub.model.firmware)
    if fw and fw < MIN_FIRMWARE:
        _LOGGER.warning(
            "VoxOne %s runs firmware %s; the Home Assistant source needs %s or newer",
            api.host,
            hub.model.firmware,
            ".".join(map(str, MIN_FIRMWARE)),
        )
    entry.runtime_data = hub
    entry.async_on_unload(stream.stop)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: VoxOneConfigEntry) -> bool:
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_migrate_entry(hass: HomeAssistant, entry: VoxOneConfigEntry) -> bool:
    """GEN1 entries (VoxOneHA 1.x, version < 3) cannot talk to GEN2: remove and add again."""
    if entry.version < 3:
        _LOGGER.error(
            "VoxOne entry '%s' was created by VoxOneHA 1.x for GEN1 firmware. VoxOneHA 2.x "
            "supports only VoxOne GEN2 (MAIN >= 2.0.12): remove this entry and add the device "
            "again.",
            entry.title,
        )
        return False
    return True
