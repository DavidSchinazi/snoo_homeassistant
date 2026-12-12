"""Support for Snoo Switches."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, override

from python_snoo.containers import SnooData, SnooDevice
from python_snoo.exceptions import SnooCommandException
from python_snoo.snoo import Snoo

from homeassistant.components.switch import SwitchEntity, SwitchEntityDescription
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .baby_settings import SnooSettingsError
from .const import DOMAIN
from .coordinator import SnooConfigEntry
from .entity import SnooDescriptionEntity, SnooSettingsEntity


@dataclass(frozen=True, kw_only=True)
class SnooSwitchEntityDescription(SwitchEntityDescription):
    """Describes a Snoo sensor."""

    value_fn: Callable[[SnooData], bool]
    set_value_fn: Callable[[Snoo, SnooDevice, SnooData, bool], Awaitable[None]]


BINARY_SENSOR_DESCRIPTIONS: list[SnooSwitchEntityDescription] = [
    SnooSwitchEntityDescription(
        key="sticky_white_noise",
        translation_key="sticky_white_noise",
        value_fn=lambda data: data.state_machine.sticky_white_noise == "on",
        set_value_fn=lambda snoo_api, device, _, state: snoo_api.set_sticky_white_noise(
            device, state
        ),
    ),
    SnooSwitchEntityDescription(
        key="hold",
        translation_key="hold",
        value_fn=lambda data: data.state_machine.hold == "on",
        set_value_fn=lambda snoo_api, device, data, state: snoo_api.set_level(
            device, data.state_machine.level, state
        ),
    ),
]


@dataclass(frozen=True, kw_only=True)
class SnooSettingSwitchEntityDescription(SwitchEntityDescription):
    """Describes a Snoo on/off setting stored in the cloud."""

    setting: str


SETTING_SWITCH_DESCRIPTIONS: list[SnooSettingSwitchEntityDescription] = [
    SnooSettingSwitchEntityDescription(
        key="motion_limiter",
        translation_key="motion_limiter",
        setting="motionLimiter",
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
        SnooSwitch(coordinator, description)
        for coordinator in coordinators.values()
        for description in BINARY_SENSOR_DESCRIPTIONS
    )
    async_add_entities(
        SnooSettingSwitch(coordinator.settings, description)
        for coordinator in coordinators.values()
        if coordinator.settings is not None
        for description in SETTING_SWITCH_DESCRIPTIONS
    )


class SnooSwitch(SnooDescriptionEntity, SwitchEntity):
    """A switch using Snoo coordinator."""

    entity_description: SnooSwitchEntityDescription

    @property
    @override
    def is_on(self) -> bool | None:
        """Return True if entity is on."""
        return self.entity_description.value_fn(self.coordinator.data)

    @override
    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn the entity on."""
        try:
            await self.entity_description.set_value_fn(
                self.coordinator.snoo,
                self.coordinator.device,
                self.coordinator.data,
                True,
            )
        except SnooCommandException as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="switch_on_failed",
                translation_placeholders={"name": str(self.name)},
            ) from err

    @override
    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn the entity off."""
        try:
            await self.entity_description.set_value_fn(
                self.coordinator.snoo,
                self.coordinator.device,
                self.coordinator.data,
                False,
            )
        except SnooCommandException as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="switch_off_failed",
                translation_placeholders={"name": str(self.name)},
            ) from err


class SnooSettingSwitch(SnooSettingsEntity, SwitchEntity):
    """A Snoo on/off setting stored in the cloud."""

    entity_description: SnooSettingSwitchEntityDescription

    @property
    @override
    def is_on(self) -> bool | None:
        """Return True if the setting is on."""
        value = self.coordinator.data.get(self.entity_description.setting)
        return value if isinstance(value, bool) else None

    async def _async_set(self, on: bool, translation_key: str) -> None:
        try:
            await self.coordinator.async_set({self.entity_description.setting: on})
        except SnooSettingsError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key=translation_key,
                translation_placeholders={"name": str(self.name)},
            ) from err

    @override
    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn the setting on."""
        await self._async_set(True, "switch_on_failed")

    @override
    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn the setting off."""
        await self._async_set(False, "switch_off_failed")
