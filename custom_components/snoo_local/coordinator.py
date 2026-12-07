"""Support for Snoo Coordinators.

Each SNOO is driven over whichever channel is reachable. When the bassinet can
be found on the local network the coordinator streams its on-device ``/state``
endpoint and sends commands straight to it on the LAN; otherwise it falls back
to the cloud (``python-snoo`` over MQTT). Either way the coordinator's data is a
:class:`SnooData` and commands go through an object with ``python-snoo``'s
command interface, so the entity platforms need no knowledge of which channel is
in use.
"""

from __future__ import annotations

import asyncio
import functools
import threading
from typing import Any

from python_snoo.containers import SnooData, SnooDevice
from python_snoo.exceptions import SnooCommandException
from python_snoo.snoo import Snoo

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
import logging

from .discovery import async_resolve_host
from .snoo_local import SnooLocalDevice, SnooLocalError

type SnooConfigEntry = ConfigEntry[dict[str, SnooCoordinator]]

_LOGGER = logging.getLogger(__name__)

# Delay before reconnecting after the local stream drops or errors.
RECONNECT_DELAY = 5.0


class SnooLocalCommands:
    """Adapts the on-device LAN client to ``python-snoo``'s command interface.

    The entity platforms call ``coordinator.snoo.<command>(device, ...)``. For a
    cloud device that object is the ``python-snoo`` :class:`Snoo`; for a local
    device it is this adapter, which runs the blocking LAN client in the executor
    and raises
    :class:`SnooCommandException` on failure so the entities' error handling is
    identical. The ``device`` argument is accepted for signature compatibility
    and ignored (the adapter already targets one device).
    """

    def __init__(self, hass: HomeAssistant, client: SnooLocalDevice) -> None:
        self._hass = hass
        self._client = client

    async def _run(self, call: Any) -> None:
        try:
            await self._hass.async_add_executor_job(call)
        except SnooLocalError as err:
            raise SnooCommandException(str(err)) from err

    async def start_snoo(self, device: SnooDevice) -> None:
        """Start a soothing session."""
        await self._run(self._client.start)

    async def set_sticky_white_noise(self, device: SnooDevice, on: bool) -> None:
        """Turn sticky white noise (Sleepytime sounds) on or off."""
        await self._run(functools.partial(self._client.set_white_noise, on))

    async def set_level(
        self, device: SnooDevice, level: Any, hold: bool = False
    ) -> None:
        """Go to a soothing level, optionally holding (level lock) at it."""
        state = level.value if hasattr(level, "value") else str(level)
        await self._run(
            functools.partial(
                self._client.send_command,
                "go_to_state",
                state=state,
                hold="on" if hold else "off",
            )
        )


class SnooCoordinator(DataUpdateCoordinator[SnooData]):
    """Snoo coordinator."""

    config_entry: SnooConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        entry: SnooConfigEntry,
        device: SnooDevice,
        snoo: Snoo,
        local: tuple[str, str] | None = None,
    ) -> None:
        """Set up Snoo Coordinator.

        ``local`` is ``(token, cert_fp)`` from the device's cloud
        ``localConnection`` block when the SNOO can be driven over the LAN, or
        ``None`` to use the cloud. ``snoo`` is the shared cloud client, kept for
        the cloud channel and for disconnecting on unload even when this device
        ends up local.
        """
        super().__init__(
            hass,
            name=device.name,
            config_entry=entry,
            logger=_LOGGER,
        )
        self.device_unique_id = device.serialNumber
        self.device = device
        self.sensor_data_set: bool = False
        self.snoo = snoo
        self.cloud = snoo
        # The LAN name the SNOO advertises over mDNS is Snoo_<first 4 serial
        # digits>, and its TLS server name is <that>.local.
        mdns_id = device.serialNumber[:4]
        self.instance_name = f"Snoo_{mdns_id}"
        self._local_client: SnooLocalDevice | None = None
        if local is not None:
            token, cert_fp = local
            self._local_client = SnooLocalDevice(
                host="",
                token=token,
                sni=f"{self.instance_name}.local",
                cert_fp=cert_fp,
            )
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()

    async def setup(self) -> None:
        """Bring up the LAN channel if possible, else the cloud channel."""
        if self._local_client is not None:
            try:
                await self._setup_local()
            except Exception as err:  # noqa: BLE001 - any LAN failure falls back
                _LOGGER.warning(
                    "SNOO %s not reachable on the LAN (%s); falling back to the "
                    "cloud channel",
                    self.instance_name,
                    err,
                )
            else:
                _LOGGER.info(
                    "SNOO %s connected over the LAN (local channel)",
                    self.instance_name,
                )
                return
        await self._setup_cloud()

    async def _setup_cloud(self) -> None:
        """Subscribe over the cloud (``python-snoo`` over MQTT)."""
        self.snoo = self.cloud
        self.snoo.start_subscribe(self.device, self.async_set_updated_data)
        # After we subscribe - get the status so that we have something to start
        # with. We only need to do this once. The device will auto update otherwise.
        await self.snoo.get_status(self.device)
        _LOGGER.info(
            "SNOO %s using the cloud channel", self.instance_name
        )

    async def _setup_local(self) -> None:
        """Resolve the device over mDNS, seed state, and start the LAN reader."""
        assert self._local_client is not None
        await self._async_resolve_host()
        raw = await self.hass.async_add_executor_job(self._local_client.get_state)
        self.async_set_updated_data(SnooData.from_dict(raw))
        # Commands now go to the device directly instead of through the cloud.
        self.snoo = SnooLocalCommands(self.hass, self._local_client)
        self._thread = threading.Thread(
            target=self._run_stream,
            name=f"snoo_local_{self.device_unique_id}",
            daemon=True,
        )
        self._thread.start()

    async def _async_resolve_host(self) -> None:
        """Resolve the mDNS instance name and point the client at the result."""
        assert self._local_client is not None
        host = await async_resolve_host(self.hass, self.instance_name)
        if not host:
            raise SnooLocalError(
                f"Could not find {self.instance_name} on the network via mDNS"
            )
        self._local_client.host = host

    def _resolve_host_blocking(self) -> None:
        """Re-resolve the host from the reader thread (best effort)."""
        try:
            host = asyncio.run_coroutine_threadsafe(
                async_resolve_host(self.hass, self.instance_name), self.hass.loop
            ).result(10)
        except Exception:  # noqa: BLE001 - keep the last known host on any failure
            return
        if host and self._local_client is not None:
            self._local_client.host = host

    def _run_stream(self) -> None:
        """Background thread: read the SSE stream, push SnooData to the loop."""
        assert self._local_client is not None
        while not self._stop.is_set():
            # Re-resolve first so a DHCP change is picked up on reconnect.
            self._resolve_host_blocking()
            try:
                for raw in self._local_client.stream_state(
                    should_stop=self._stop.is_set
                ):
                    if self._stop.is_set():
                        break
                    try:
                        data = SnooData.from_dict(raw)
                    except Exception:  # noqa: BLE001 - skip a malformed event
                        _LOGGER.debug("Skipping unparseable SNOO state: %s", raw)
                        continue
                    self.hass.loop.call_soon_threadsafe(
                        self.async_set_updated_data, data
                    )
            except SnooLocalError as err:
                self.hass.loop.call_soon_threadsafe(self.async_set_update_error, err)
            except Exception:  # noqa: BLE001 - never let the reader thread die
                _LOGGER.exception("Unexpected error in SNOO state stream")
            if self._stop.wait(RECONNECT_DELAY):
                break

    async def async_shutdown(self) -> None:
        """Stop the LAN reader (if any), then tear the coordinator down."""
        self._stop.set()
        if self._thread is not None:
            await self.hass.async_add_executor_job(self._thread.join, 5.0)
        await super().async_shutdown()
