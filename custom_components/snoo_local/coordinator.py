"""Update coordinator for the local SNOO integration.

The device's ``/state`` endpoint is a push stream (Server-Sent Events), so this
coordinator does not poll. It fetches one snapshot at setup to confirm
connectivity and seed data, then runs a dedicated background thread that reads
the blocking SSE stream and pushes each update onto the Home Assistant event
loop via :meth:`async_set_updated_data`.
"""

from __future__ import annotations

import threading
import time
from typing import TYPE_CHECKING, Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from .const import DOMAIN, LOGGER
from .snoo_local import SnooLocalDevice, SnooLocalError

if TYPE_CHECKING:
    from . import SnooLocalConfigEntry

# Delay before reconnecting after the stream drops or errors.
RECONNECT_DELAY = 5.0


class SnooLocalCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Streams state from one SNOO and relays commands to it."""

    config_entry: "SnooLocalConfigEntry"

    def __init__(
        self,
        hass: HomeAssistant,
        entry: "SnooLocalConfigEntry",
        device: SnooLocalDevice,
    ) -> None:
        super().__init__(
            hass,
            LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=None,  # push, not poll
        )
        self.device = device
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()

    async def async_setup(self) -> None:
        """Confirm connectivity, seed state, and start the background reader.

        Raises :class:`SnooLocalError` if the first snapshot can't be fetched,
        which the setup entry turns into ``ConfigEntryNotReady``.
        """
        data = await self.hass.async_add_executor_job(self.device.get_state)
        self.async_set_updated_data(data)
        self._thread = threading.Thread(
            target=self._run_stream, name=f"{DOMAIN}_stream", daemon=True
        )
        self._thread.start()

    async def async_refresh_once(self) -> None:
        """Fetch a single snapshot now (used right after sending a command)."""
        try:
            data = await self.hass.async_add_executor_job(self.device.get_state)
        except SnooLocalError as err:
            self.async_set_update_error(err)
            return
        self.async_set_updated_data(data)

    def _run_stream(self) -> None:
        """Background thread: read the SSE stream, push updates to the loop."""
        while not self._stop.is_set():
            try:
                for state in self.device.stream_state(should_stop=self._stop.is_set):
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
