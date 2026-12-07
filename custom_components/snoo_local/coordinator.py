"""Update coordinator for the local SNOO integration.

One coordinator per device, mirroring the core ``snoo`` hub model: an account
config entry owns a ``dict[serial, SnooLocalCoordinator]``. The device's
``/state`` endpoint is a push stream (Server-Sent Events), so this does not
poll. It resolves the SNOO's current LAN address from its mDNS instance name,
fetches one snapshot at setup to confirm connectivity and seed data, then runs a
dedicated background thread that reads the blocking SSE stream and pushes each
update onto the Home Assistant event loop. The address is re-resolved before
every (re)connect, so a DHCP lease change heals itself.
"""

from __future__ import annotations

import asyncio
import threading
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from .const import DOMAIN, LOGGER
from .discovery import async_resolve_host
from .snoo_local import SnooDevice, SnooLocalDevice, SnooLocalError

# Delay before reconnecting after the stream drops or errors.
RECONNECT_DELAY = 5.0


class SnooLocalCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Streams state from one SNOO and relays commands to it."""

    config_entry: "SnooLocalConfigEntry"

    def __init__(
        self,
        hass: HomeAssistant,
        entry: "SnooLocalConfigEntry",
        device: SnooDevice,
        client: SnooLocalDevice,
    ) -> None:
        super().__init__(
            hass,
            LOGGER,
            config_entry=entry,
            name=device.name,
            update_interval=None,  # push, not poll
        )
        self.device = device
        self.client = client
        self.device_unique_id = device.serial
        self.instance_name = device.instance_name
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()

    async def async_setup(self) -> None:
        """Resolve the device, confirm connectivity, and start the reader.

        Raises :class:`SnooLocalError` if the device can't be found on the
        network or the first snapshot can't be fetched.
        """
        await self._async_resolve_host()
        data = await self.hass.async_add_executor_job(self.client.get_state)
        self.async_set_updated_data(data)
        self._thread = threading.Thread(
            target=self._run_stream,
            name=f"{DOMAIN}_{self.device_unique_id}",
            daemon=True,
        )
        self._thread.start()

    async def _async_resolve_host(self) -> None:
        """Resolve the mDNS instance name and point the client at the result."""
        host = await async_resolve_host(self.hass, self.instance_name)
        if not host:
            raise SnooLocalError(
                f"Could not find {self.instance_name} on the network via mDNS"
            )
        self.client.host = host

    def _resolve_host_blocking(self) -> None:
        """Re-resolve the host from the reader thread (best effort)."""
        try:
            host = asyncio.run_coroutine_threadsafe(
                async_resolve_host(self.hass, self.instance_name), self.hass.loop
            ).result(10)
        except Exception:  # noqa: BLE001 - keep the last known host on any failure
            return
        if host:
            self.client.host = host

    async def async_refresh_once(self) -> None:
        """Fetch a single snapshot now (used right after sending a command)."""
        try:
            data = await self.hass.async_add_executor_job(self.client.get_state)
        except SnooLocalError as err:
            self.async_set_update_error(err)
            return
        self.async_set_updated_data(data)

    def _run_stream(self) -> None:
        """Background thread: read the SSE stream, push updates to the loop."""
        while not self._stop.is_set():
            # Re-resolve first so a DHCP change is picked up on reconnect.
            self._resolve_host_blocking()
            try:
                for state in self.client.stream_state(should_stop=self._stop.is_set):
                    if self._stop.is_set():
                        break
                    self.hass.loop.call_soon_threadsafe(self.async_set_updated_data, state)
            except SnooLocalError as err:
                self.hass.loop.call_soon_threadsafe(self.async_set_update_error, err)
            except Exception:  # noqa: BLE001 - never let the reader thread die silently
                LOGGER.exception("Unexpected error in SNOO state stream")
            if self._stop.wait(RECONNECT_DELAY):
                break

    async def async_shutdown(self) -> None:
        """Stop the background reader, then tear the coordinator down."""
        self._stop.set()
        if self._thread is not None:
            await self.hass.async_add_executor_job(self._thread.join, 5.0)
        await super().async_shutdown()


type SnooLocalConfigEntry = ConfigEntry[dict[str, SnooLocalCoordinator]]
