"""Switches for the local SNOO integration."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant

from .coordinator import SnooLocalCoordinator
from .entity import SnooLocalEntity, as_bool

if TYPE_CHECKING:
    from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

    from .coordinator import SnooLocalConfigEntry


async def async_setup_entry(
    hass: HomeAssistant,
    entry: "SnooLocalConfigEntry",
    async_add_entities: "AddConfigEntryEntitiesCallback",
) -> None:
    """Set up the SNOO switches for every device on the account."""
    entities: list[SnooLocalEntity] = []
    for coordinator in entry.runtime_data.values():
        entities.append(SnooSessionSwitch(coordinator))
        entities.append(SnooWhiteNoiseSwitch(coordinator))
    async_add_entities(entities)


class SnooSessionSwitch(SnooLocalEntity, SwitchEntity):
    """Start/stop a soothing session."""

    _attr_translation_key = "session"
    _attr_icon = "mdi:bed"

    def __init__(self, coordinator: SnooLocalCoordinator) -> None:
        super().__init__(coordinator, "session")

    @property
    def is_on(self) -> bool:
        return as_bool(self._state_machine.get("is_active_session"))

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.async_send(self.coordinator.client.start)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.async_send(self.coordinator.client.stop)


class SnooWhiteNoiseSwitch(SnooLocalEntity, SwitchEntity):
    """Sticky white noise on/off."""

    _attr_translation_key = "white_noise"
    _attr_icon = "mdi:waveform"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: SnooLocalCoordinator) -> None:
        super().__init__(coordinator, "white_noise")

    @property
    def is_on(self) -> bool:
        return as_bool(self._state_machine.get("sticky_white_noise"))

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.async_send(self.coordinator.client.set_white_noise, True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.async_send(self.coordinator.client.set_white_noise, False)
