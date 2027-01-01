"""Config flow for VoxOne GEN2: host, port and the administrator password.

The device publishes no MAC or serial number (GEN2 privacy rule), so an entry is identified by
``host:port`` (give the device a fixed address in the router). No zeroconf: GEN2 firmware does
not advertise an mDNS service yet.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import aiohttp
import voluptuous as vol
from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.helpers.aiohttp_client import async_create_clientsession

from .api import VoxOneApi
from .const import (
    CONF_HOST,
    CONF_NAME,
    CONF_PASSWORD,
    CONF_PORT,
    DEFAULT_PORT,
    DOMAIN,
    MIN_FIRMWARE,
)
from .exceptions import (
    VoxOneAuthError,
    VoxOneConnectionError,
    VoxOneError,
    VoxOneRateLimitedError,
    VoxOneSetupRequiredError,
)
from .protocol import version_tuple


def _unique_id(host: str, port: int) -> str:
    return f"{host.strip().lower()}:{port}"


async def validate(hass: Any, host: str, port: int, password: str) -> tuple[str | None, str | None]:
    """(error key, firmware). Logs in once; nothing secret is kept."""
    session = async_create_clientsession(hass, cookie_jar=aiohttp.DummyCookieJar())
    api = VoxOneApi(session, host, port, password)
    try:
        info = await api.session_info()
        if info.get("account") != "ready":
            return "device_unconfigured", None
        system = await api.system()
        fw = system.get("firmware") if isinstance(system, dict) else None
        if version_tuple(fw) and version_tuple(fw) < MIN_FIRMWARE:
            return "firmware_too_old", fw
        await api.login()
        return None, fw
    except VoxOneAuthError:
        return "invalid_auth", None
    except VoxOneRateLimitedError:
        return "rate_limited", None
    except VoxOneSetupRequiredError:
        return "device_unconfigured", None
    except (VoxOneConnectionError, VoxOneError):
        return "cannot_connect", None
    finally:
        api.drop_session()


class VoxOneConfigFlow(ConfigFlow, domain=DOMAIN):
    """VoxOne GEN2 (entry version 3; 1.x entries were GEN1)."""

    VERSION = 3

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            host = user_input[CONF_HOST].strip()
            port = int(user_input.get(CONF_PORT, DEFAULT_PORT))
            password = user_input.get(CONF_PASSWORD) or ""
            await self.async_set_unique_id(_unique_id(host, port))
            self._abort_if_unique_id_configured()
            error, fw = await validate(self.hass, host, port, password)
            if error is None:
                return self.async_create_entry(
                    title=user_input.get(CONF_NAME) or f"VoxOne ({host})",
                    data={CONF_HOST: host, CONF_PORT: port, CONF_PASSWORD: password},
                )
            errors["base"] = error
        schema = vol.Schema(
            {
                vol.Required(CONF_HOST): str,
                vol.Optional(CONF_PORT, default=DEFAULT_PORT): int,
                vol.Required(CONF_PASSWORD): str,
                vol.Optional(CONF_NAME): str,
            }
        )
        return self.async_show_form(step_id="user", data_schema=schema, errors=errors)

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            error, _fw = await validate(
                self.hass,
                entry.data[CONF_HOST],
                entry.data.get(CONF_PORT, DEFAULT_PORT),
                user_input[CONF_PASSWORD],
            )
            if error is None:
                return self.async_update_reload_and_abort(
                    entry, data_updates={CONF_PASSWORD: user_input[CONF_PASSWORD]}
                )
            errors["base"] = error
        return self.async_show_form(
            step_id="reauth_confirm",
            errors=errors,
            data_schema=vol.Schema({vol.Required(CONF_PASSWORD): str}),
            description_placeholders={"name": entry.title},
        )
