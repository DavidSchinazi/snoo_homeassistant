"""Update coordinators for the SNOO integration.

An account config entry owns one coordinator per SNOO. Each SNOO is driven over
whichever channel is reachable: the on-device LAN API when the bassinet can be
found on the local network (:class:`SnooLocalCoordinator`), otherwise the
Happiest Baby cloud (:class:`SnooCloudCoordinator`, in :mod:`.cloud`). Both
feed the entities the same normalized state dict and expose the same async
command methods, so the entity code never has to know which channel is in use.
"""

from __future__ import annotations

import asyncio
import threading
from abc import abstractmethod
from dataclasses import dataclass, field
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from .const import DOMAIN, LEVEL_OPTION_TO_ARG, LOGGER
from .discovery import async_resolve_host
from .snoo_local import SnooDevice, SnooLocalDevice, SnooLocalError

# Delay before reconnecting after the local stream drops or errors.
RECONNECT_DELAY = 5.0


def normalize_cloud_state(data: Any) -> dict[str, Any]:
    """Map a ``python-snoo`` ``SnooData`` onto the dict the entities read.

    The local ``/state`` payload and the cloud ``SnooData`` share the same
    device field names, so this only has to pick out the handful the entities
    use. Duck-typed on purpose (reads ``.state_machine.*`` and ``.rx_signal``)
    so it can be unit-tested without ``python-snoo`` installed. ``state`` is a
    ``StrEnum`` at runtime, so ``str()`` yields the device's state name
    (e.g. ``"BASELINE"``), exactly as the local API reports it.
    """
    sm = data.state_machine
    return {
        "state_machine": {
            "state": str(sm.state),
            "is_active_session": sm.is_active_session,
            "sticky_white_noise": sm.sticky_white_noise,
        },
        "rx_signal": data.rx_signal,
    }


class SnooCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Base coordinator: shared identity and the channel-agnostic command API.

    Subclasses drive one SNOO over a specific channel and must populate
    ``self.data`` with the normalized state dict and implement the four command
    methods below. ``connection`` names the channel ("local" or "cloud") for
    logging and diagnostics.
    """

    config_entry: "SnooConfigEntry"
    connection: str = "unknown"

    def __init__(
        self,
        hass: HomeAssistant,
        entry: "SnooConfigEntry",
        device: SnooDevice,
    ) -> None:
        super().__init__(
            hass,
            LOGGER,
            config_entry=entry,
            name=device.name,
            update_interval=None,  # push, not poll
        )
        self.device = device
        self.device_unique_id = device.serial

    async def async_setup(self) -> None:
        """Bring the channel up and seed initial data. Raises on failure."""
        raise NotImplementedError

    @abstractmethod
    async def async_start(self) -> None:
        """Start a soothing session."""

    @abstractmethod
    async def async_stop(self) -> None:
        """Stop the session (return the device to ONLINE)."""

    @abstractmethod
    async def async_set_white_noise(self, on: bool) -> None:
        """Turn sticky white noise on or off."""

    @abstractmethod
    async def async_set_level(self, option: str) -> None:
        """Set the soothing level (a ``LEVEL_OPTIONS`` string)."""


class SnooLocalCoordinator(SnooCoordinator):
    """Streams state from one SNOO over the LAN and relays commands to it."""

    connection = "local"

    def __init__(
        self,
        hass: HomeAssistant,
        entry: "SnooConfigEntry",
        device: SnooDevice,
        client: SnooLocalDevice,
    ) -> None:
        super().__init__(hass, entry, device)
        self.client = client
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

    async def _run_command(self, func: Any, *args: Any) -> None:
        """Run a blocking device command, then refresh state once."""
        try:
            await self.hass.async_add_executor_job(func, *args)
        except SnooLocalError as err:
            raise HomeAssistantError(f"SNOO command failed: {err}") from err
        await self.async_refresh_once()

    async def async_start(self) -> None:
        await self._run_command(self.client.start)

    async def async_stop(self) -> None:
        await self._run_command(self.client.stop)

    async def async_set_white_noise(self, on: bool) -> None:
        await self._run_command(self.client.set_white_noise, on)

    async def async_set_level(self, option: str) -> None:
        await self._run_command(self.client.set_level, LEVEL_OPTION_TO_ARG[option])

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


@dataclass
class SnooRuntimeData:
    """What an account config entry carries at runtime.

    ``coordinators`` is keyed by device serial. ``snoo`` is the shared
    ``python-snoo`` client, created only when at least one device fell back to
    the cloud channel; it is disconnected on unload.
    """

    coordinators: dict[str, SnooCoordinator] = field(default_factory=dict)
    snoo: Any = None


type SnooConfigEntry = ConfigEntry[SnooRuntimeData]
