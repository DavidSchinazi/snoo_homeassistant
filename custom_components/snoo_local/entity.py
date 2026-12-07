"""Base entity for the local SNOO integration."""

from __future__ import annotations

from typing import Any, Callable

from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .snoo_local import SnooLocalError

from .const import CONF_SERIAL, DOMAIN, MANUFACTURER, MODEL
from .coordinator import SnooLocalCoordinator


def as_bool(value: Any) -> bool:
    """Coerce a device field to bool (handles true booleans and "on"/"true")."""
    if isinstance(value, str):
        return value.strip().lower() in ("on", "true", "1", "yes", "active")
    return bool(value)


class SnooLocalEntity(CoordinatorEntity[SnooLocalCoordinator]):
    """Common device info + state access for SNOO entities."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: SnooLocalCoordinator, key: str) -> None:
        super().__init__(coordinator)
        serial = coordinator.config_entry.data[CONF_SERIAL]
        self._attr_unique_id = f"{serial}_{key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, serial)},
            name=coordinator.config_entry.title,
            manufacturer=MANUFACTURER,
            model=MODEL,
            serial_number=serial,
        )

    @property
    def _state_machine(self) -> dict[str, Any]:
        """The device's current ``state_machine`` block (or empty)."""
        return (self.coordinator.data or {}).get("state_machine", {})

    async def async_send(self, func: Callable[..., Any], *args: Any) -> None:
        """Run a blocking device command, then refresh state once."""
        try:
            await self.hass.async_add_executor_job(func, *args)
        except SnooLocalError as err:
            raise HomeAssistantError(f"SNOO command failed: {err}") from err
        await self.coordinator.async_refresh_once()
