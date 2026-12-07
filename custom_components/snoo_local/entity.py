"""Base entity for the SNOO integration."""

from __future__ import annotations

from typing import Any

from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, MANUFACTURER, MODEL
from .coordinator import SnooCoordinator


def as_bool(value: Any) -> bool:
    """Coerce a device field to bool (handles true booleans and "on"/"true")."""
    if isinstance(value, str):
        return value.strip().lower() in ("on", "true", "1", "yes", "active")
    return bool(value)


class SnooLocalEntity(CoordinatorEntity[SnooCoordinator]):
    """Common device info + state access for SNOO entities.

    Works with either coordinator channel (LAN or cloud): both expose the same
    normalized ``coordinator.data`` and the same command methods.
    """

    _attr_has_entity_name = True

    def __init__(self, coordinator: SnooCoordinator, key: str) -> None:
        super().__init__(coordinator)
        serial = coordinator.device_unique_id
        self._attr_unique_id = f"{serial}_{key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, serial)},
            name=coordinator.device.name,
            manufacturer=MANUFACTURER,
            model=MODEL,
            serial_number=serial,
        )

    @property
    def _state_machine(self) -> dict[str, Any]:
        """The device's current ``state_machine`` block (or empty)."""
        return (self.coordinator.data or {}).get("state_machine", {})
