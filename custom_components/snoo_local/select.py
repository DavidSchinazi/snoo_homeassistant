"""Soothing-level select for the local SNOO integration."""

from __future__ import annotations

from typing import TYPE_CHECKING

from homeassistant.components.select import SelectEntity
from homeassistant.core import HomeAssistant

from .const import LEVEL_OPTIONS, LEVEL_STATE_TO_OPTION
from .coordinator import SnooCoordinator
from .entity import SnooLocalEntity

if TYPE_CHECKING:
    from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

    from .coordinator import SnooConfigEntry


async def async_setup_entry(
    hass: HomeAssistant,
    entry: "SnooConfigEntry",
    async_add_entities: "AddConfigEntryEntitiesCallback",
) -> None:
    """Set up the SNOO soothing-level select for every device on the account."""
    async_add_entities(
        SnooLevelSelect(coordinator)
        for coordinator in entry.runtime_data.coordinators.values()
    )


class SnooLevelSelect(SnooLocalEntity, SelectEntity):
    """Set the soothing level (also starts motion at that level)."""

    _attr_translation_key = "level"
    _attr_icon = "mdi:sine-wave"
    _attr_options = LEVEL_OPTIONS

    def __init__(self, coordinator: SnooCoordinator) -> None:
        super().__init__(coordinator, "level")

    @property
    def current_option(self) -> str | None:
        # None when stopped/idle or mid-transition (state isn't a fixed level).
        return LEVEL_STATE_TO_OPTION.get(self._state_machine.get("state", ""))

    async def async_select_option(self, option: str) -> None:
        await self.coordinator.async_set_level(option)
