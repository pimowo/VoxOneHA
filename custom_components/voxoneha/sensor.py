"""Sensors: Wi-Fi RSSI, uptime and stream bitrate (state stream sections system / meter)."""

from __future__ import annotations

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.const import (
    SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
    EntityCategory,
    UnitOfDataRate,
    UnitOfTime,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .entity import VoxOneEntity
from .models import VoxOneConfigEntry, VoxOneHub


async def async_setup_entry(
    hass: HomeAssistant, entry: VoxOneConfigEntry, add: AddEntitiesCallback
) -> None:
    hub = entry.runtime_data
    add([RssiSensor(hub, entry), UptimeSensor(hub, entry), BitrateSensor(hub, entry)])


class RssiSensor(VoxOneEntity, SensorEntity):
    _attr_translation_key = "rssi"
    _attr_device_class = SensorDeviceClass.SIGNAL_STRENGTH
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = SIGNAL_STRENGTH_DECIBELS_MILLIWATT
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, hub: VoxOneHub, entry: VoxOneConfigEntry) -> None:
        super().__init__(hub, entry, "sensor_rssi")

    @property
    def native_value(self) -> int | None:
        net = self.hub.model.system.get("network")
        rssi = net.get("rssi") if isinstance(net, dict) else None
        return rssi if isinstance(rssi, int) else None


class UptimeSensor(VoxOneEntity, SensorEntity):
    _attr_translation_key = "uptime"
    _attr_device_class = SensorDeviceClass.DURATION
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_native_unit_of_measurement = UnitOfTime.SECONDS
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, hub: VoxOneHub, entry: VoxOneConfigEntry) -> None:
        super().__init__(hub, entry, "sensor_uptime")

    @property
    def native_value(self) -> int | None:
        up = self.hub.model.system.get("uptimeS")
        return up if isinstance(up, int) else None


class BitrateSensor(VoxOneEntity, SensorEntity):
    _attr_translation_key = "bitrate"
    _attr_device_class = SensorDeviceClass.DATA_RATE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfDataRate.KILOBITS_PER_SECOND

    def __init__(self, hub: VoxOneHub, entry: VoxOneConfigEntry) -> None:
        super().__init__(hub, entry, "sensor_bitrate")

    @property
    def native_value(self) -> int | None:
        m = self.hub.model
        if m.audio.get("state") != "playing":
            return None  # only a real stream has a bitrate (VoxOneBT reports none)
        b = m.meter.get("bitrate")
        return round(b / 1000) if isinstance(b, int) and b > 0 else None
