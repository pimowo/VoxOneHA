"""Base entity: push updates from the hub, availability = the state stream is synced."""

from __future__ import annotations

from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import Entity

from .const import DOMAIN, MANUFACTURER, MODEL
from .models import VoxOneConfigEntry, VoxOneHub


class VoxOneEntity(Entity):
    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, hub: VoxOneHub, entry: VoxOneConfigEntry, key: str) -> None:
        self.hub = hub
        uid = entry.unique_id or entry.entry_id
        self._attr_unique_id = f"{uid}_{key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, uid)},
            manufacturer=MANUFACTURER,
            model=MODEL,
            name=entry.title,
            configuration_url=hub.api.base_url + "/",
            sw_version=hub.model.firmware,
        )

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(self.hub.add_listener(self.async_write_ha_state))

    @property
    def available(self) -> bool:
        return self.hub.available
