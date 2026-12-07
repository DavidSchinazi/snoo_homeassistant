"""Sensors for the local SNOO integration."""

from __future__ import annotations

from typing import TYPE_CHECKING

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import EntityCategory, SIGNAL_STRENGTH_DECIBELS_MILLIWATT
from homeassistant.core import HomeAssistant

from .coordinator import SnooLocalCoordinator
from .entity import SnooLocalEntity

if TYPE_CHECKING:
    from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

    from .coordinator import SnooLocalConfigEntry


async def async_setup_entry(
    hass: HomeAssistant,
    entry: "SnooLocalConfigEntry",
    async_add_entities: "AddConfigEntryEntitiesCallback",
) -> None:
    """Set up the SNOO sensors for every device on the account."""
    entities: list[SnooLocalEntity] = []
    for coordinator in entry.runtime_data.values():
        entities.append(SnooStatusSensor(coordinator))
        entities.append(SnooSignalSensor(coordinator))
    async_add_entities(entities)


class SnooStatusSensor(SnooLocalEntity, SensorEntity):
    """The device's current state-machine state (ONLINE, BASELINE, LEVEL1, …)."""

    _attr_translation_key = "status"
    _attr_icon = "mdi:state-machine"

    def __init__(self, coordinator: SnooLocalCoordinator) -> None:
        super().__init__(coordinator, "status")

    @property
    def native_value(self) -> str | None:
        return self._state_machine.get("state")


class SnooSignalSensor(SnooLocalEntity, SensorEntity):
    """Wi-Fi signal strength reported by the device."""

    _attr_device_class = SensorDeviceClass.SIGNAL_STRENGTH
    _attr_native_unit_of_measurement = SIGNAL_STRENGTH_DECIBELS_MILLIWATT
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False

    def __init__(self, coordinator: SnooLocalCoordinator) -> None:
        super().__init__(coordinator, "rssi")

    @property
    def native_value(self) -> int | None:
        rssi = (self.coordinator.data or {}).get("rx_signal", {}).get("rssi")
        return rssi if isinstance(rssi, (int, float)) else None
