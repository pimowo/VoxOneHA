"""Source select: the sources the device offers (radio, VoxOneBT once identified, HA)."""

from __future__ import annotations

from homeassistant.components.select import SelectEntity
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .entity import VoxOneEntity
from .exceptions import VoxOneApiError, VoxOneError
from .models import VoxOneConfigEntry, VoxOneHub


async def async_setup_entry(
    hass: HomeAssistant, entry: VoxOneConfigEntry, add: AddEntitiesCallback
) -> None:
    add([VoxOneSourceSelect(entry.runtime_data, entry)])


class VoxOneSourceSelect(VoxOneEntity, SelectEntity):
    _attr_translation_key = "source"

    def __init__(self, hub: VoxOneHub, entry: VoxOneConfigEntry) -> None:
        super().__init__(hub, entry, "select_source")

    @property
    def options(self) -> list[str]:
        ids = [sid for sid, _name in self.hub.model.available_sources]
        return ids or ["radio"]

    @property
    def current_option(self) -> str | None:
        return self.hub.model.active_source

    async def async_select_option(self, option: str) -> None:
        if option not in self.options:
            raise ServiceValidationError(f"VoxOne: source {option} is not offered now")
        try:
            await self.hub.api.select_source(option)
        except VoxOneApiError as err:
            raise HomeAssistantError(f"VoxOne: {err.code}") from None
        except VoxOneError as err:
            raise HomeAssistantError(f"VoxOne: {err}") from None
