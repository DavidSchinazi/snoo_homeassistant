"""Cloud-channel coordinator for the SNOO integration.

Fallback for when a SNOO can't be reached on the LAN. It drives the bassinet
through the Happiest Baby cloud with the ``python-snoo`` library: an
MQTT-over-WebSocket subscription delivers live state, and commands publish over
that same connection. A single ``Snoo`` client is shared across every device on
the account (it holds one authenticated session and its token refresh); this
module only wraps one device's subscription and commands.

``python-snoo`` is imported here, not at the integration's top level, so the
rest of the integration keeps importing with nothing beyond the standard
library — the cloud dependency is only pulled in when a fallback actually
happens.
"""

from __future__ import annotations

import asyncio
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from python_snoo.containers import SnooDevice as CloudDevice, SnooStates
from python_snoo.exceptions import SnooCommandException
from python_snoo.snoo import Snoo

from .const import LEVEL_OPTION_TO_STATE, LOGGER
from .coordinator import SnooConfigEntry, SnooCoordinator, normalize_cloud_state
from .snoo_local import SnooDevice

# How long to wait for the MQTT channel to deliver the first state snapshot.
FIRST_DATA_TIMEOUT = 30.0


class SnooCloudCoordinator(SnooCoordinator):
    """Drives one SNOO over the cloud when it isn't reachable locally."""

    connection = "cloud"

    def __init__(
        self,
        hass: HomeAssistant,
        entry: SnooConfigEntry,
        device: SnooDevice,
        snoo: Snoo,
        cloud_device: CloudDevice,
    ) -> None:
        super().__init__(hass, entry, device)
        self.snoo = snoo
        self.cloud_device = cloud_device
        self._first_data = asyncio.Event()

    def _on_push(self, data: Any) -> None:
        """Receive a pushed ``SnooData`` (called in the loop by python-snoo)."""
        self.async_set_updated_data(normalize_cloud_state(data))
        self._first_data.set()

    async def async_setup(self) -> None:
        """Subscribe over MQTT and seed initial state.

        ``start_subscribe`` opens the MQTT-over-WebSocket connection in the
        background; ``get_status`` then both confirms that connection came up
        (it waits for it, and raises if it doesn't) and prompts the device to
        emit its current state, which arrives on ``_on_push``.
        """
        self.snoo.start_subscribe(self.cloud_device, self._on_push)
        await self.snoo.get_status(self.cloud_device)
        try:
            await asyncio.wait_for(self._first_data.wait(), FIRST_DATA_TIMEOUT)
        except asyncio.TimeoutError:
            # Connected, but no snapshot yet; entities fill in on the next push.
            LOGGER.debug(
                "SNOO %s: no initial cloud snapshot within %ss",
                self.device.instance_name,
                FIRST_DATA_TIMEOUT,
            )
            self.async_set_updated_data({})

    async def _command(self, coro: Any) -> None:
        try:
            await coro
        except SnooCommandException as err:
            raise HomeAssistantError(f"SNOO cloud command failed: {err}") from err

    async def async_start(self) -> None:
        await self._command(self.snoo.start_snoo(self.cloud_device))

    async def async_stop(self) -> None:
        await self._command(self.snoo.stop_snoo(self.cloud_device))

    async def async_set_white_noise(self, on: bool) -> None:
        await self._command(self.snoo.set_sticky_white_noise(self.cloud_device, on))

    async def async_set_level(self, option: str) -> None:
        state = SnooStates(LEVEL_OPTION_TO_STATE[option])
        await self._command(self.snoo.set_level(self.cloud_device, state))
