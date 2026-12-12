"""Support for Snoo Select."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import override

from python_snoo.containers import SnooData, SnooDevice, SnooLevels
from python_snoo.exceptions import SnooCommandException
from python_snoo.snoo import Snoo

from homeassistant.components.select import SelectEntity, SelectEntityDescription
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .baby_settings import SnooSettingsError
from .const import DOMAIN
from .coordinator import SnooConfigEntry
from .entity import SnooDescriptionEntity, SnooSettingsEntity


@dataclass(frozen=True, kw_only=True)
class SnooSelectEntityDescription(SelectEntityDescription):
    """Describes a Snoo Select."""

    value_fn: Callable[[SnooData], str]
    set_value_fn: Callable[[Snoo, SnooDevice, str], Awaitable[None]]


SELECT_DESCRIPTIONS: list[SnooSelectEntityDescription] = [
    SnooSelectEntityDescription(
        key="intensity",
        translation_key="intensity",
        value_fn=lambda data: data.state_machine.level.name,
        set_value_fn=lambda snoo_api, device, state: snoo_api.set_level(
            device, SnooLevels[state]
        ),
        options=[level.name for level in SnooLevels],
    ),
]


@dataclass(frozen=True, kw_only=True)
class SnooSettingSelectEntityDescription(SelectEntityDescription):
    """Describes a Snoo setting stored in the cloud, as a select."""

    setting: str
    # Option (also its translation key) -> the value the cloud stores.
    values: dict[str, str]


SETTING_SELECT_DESCRIPTIONS: list[SnooSettingSelectEntityDescription] = [
    SnooSettingSelectEntityDescription(
        key="starting_level_volume",
        translation_key="starting_level_volume",
        setting="minimalLevelVolume",
        values={
            "no_sound": "lvl-off",
            "lowest": "lvl-2",
            "low": "lvl-1",
            "normal": "lvl0",
            "high": "lvl+1",
            "highest": "lvl+2",
        },
        options=["no_sound", "lowest", "low", "normal", "high", "highest"],
    ),
    SnooSettingSelectEntityDescription(
        key="soothing_volume",
        translation_key="soothing_volume",
        setting="soothingLevelVolume",
        values={
            "no_sound": "lvl-off",
            "normal": "lvl0",
            "high": "lvl+1",
            "highest": "lvl+2",
        },
        options=["no_sound", "normal", "high", "highest"],
    ),
]


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SnooConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up Snoo device."""
    coordinators = entry.runtime_data
    async_add_entities(
        SnooSelect(coordinator, description)
        for coordinator in coordinators.values()
        for description in SELECT_DESCRIPTIONS
    )
    async_add_entities(
        SnooSettingSelect(coordinator.settings, description)
        for coordinator in coordinators.values()
        if coordinator.settings is not None
        for description in SETTING_SELECT_DESCRIPTIONS
    )


class SnooSelect(SnooDescriptionEntity, SelectEntity):
    """A sensor using Snoo coordinator."""

    entity_description: SnooSelectEntityDescription

    @property
    @override
    def current_option(self) -> str | None:
        """Return the selected entity option to represent the entity state."""
        return self.entity_description.value_fn(self.coordinator.data)

    @override
    async def async_select_option(self, option: str) -> None:
        """Change the selected option."""
        try:
            await self.entity_description.set_value_fn(
                self.coordinator.snoo, self.device, option
            )
        except SnooCommandException as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="select_failed",
                translation_placeholders={"name": str(self.name), "option": option},
            ) from err


class SnooSettingSelect(SnooSettingsEntity, SelectEntity):
    """A Snoo setting stored in the cloud, as a select."""

    entity_description: SnooSettingSelectEntityDescription

    @property
    @override
    def current_option(self) -> str | None:
        """Return the selected option, or None for a value we don't know."""
        value = self.coordinator.data.get(self.entity_description.setting)
        for option, option_value in self.entity_description.values.items():
            if option_value == value:
                return option
        return None

    @override
    async def async_select_option(self, option: str) -> None:
        """Change the setting."""
        try:
            await self.coordinator.async_set(
                {self.entity_description.setting: self.entity_description.values[option]}
            )
        except SnooSettingsError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="select_failed",
                translation_placeholders={"name": str(self.name), "option": option},
            ) from err
