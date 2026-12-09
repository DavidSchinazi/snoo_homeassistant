"""Support for Snoo Coordinators.

Each SNOO is driven over whichever channel is reachable. When the bassinet can
be found on the local network the coordinator streams its on-device ``/state``
endpoint and sends commands straight to it on the LAN; otherwise it falls back
to the cloud (``python-snoo`` over MQTT). The choice is revisited while running:
a LAN channel that keeps failing to reconnect switches to the cloud, and a
device on the cloud is probed on the LAN periodically and switches back once it
answers. Either way the coordinator's data is a
:class:`SnooData` and commands go through an object with ``python-snoo``'s
command interface, so the entity platforms need no knowledge of which channel is
in use.
"""

from __future__ import annotations

import asyncio
import functools
import threading
import time
from collections.abc import Awaitable, Callable
from typing import Any

from python_snoo.containers import SnooData, SnooDevice
from python_snoo.exceptions import SnooCommandException
from python_snoo.snoo import Snoo

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
import logging

from .discovery import async_resolve_host
from .snoo_local import (
    SnooLocalDevice,
    SnooLocalError,
    SnooLocalNoStateError,
    fetch_devices,
    token_fingerprint,
)

type SnooConfigEntry = ConfigEntry[dict[str, SnooCoordinator]]

_LOGGER = logging.getLogger(__name__)

# Delay before reconnecting after the local stream drops or errors.
RECONNECT_DELAY = 5.0

# Consecutive LAN stream attempts that end without a single state event before
# the device switches to the cloud. A healthy connection yields the current
# state at once, so an attempt with no event is a failed one. With the 10 s
# connect timeout and RECONNECT_DELAY this is well under a minute of retrying.
LAN_FAILURES_BEFORE_CLOUD = 3

# How long the reader thread waits for a token re-fetch from the cloud before
# giving up on it.
TOKEN_REFETCH_TIMEOUT = 30.0

# While a device that has local credentials is on the cloud, how often to try
# the LAN again.
LAN_PROBE_INTERVAL = 300.0

# The local token is re-fetched from the cloud ahead of its expiry, after half
# of its remaining validity, but never more often than this (so a token close
# to, or past, its expiry is re-fetched at most hourly).
MIN_TOKEN_REFRESH_INTERVAL = 3600.0
# Used when the cloud gives no usable expiry.
DEFAULT_TOKEN_REFRESH_INTERVAL = 12 * 3600.0


def parse_token_expiry(expiry: str | int | None) -> float | None:
    """Return a ``localConnection.tokenExpiry`` as unix seconds, or ``None``.

    The cloud sends whole seconds (e.g. ``1796774400``); a value that looks
    like milliseconds is scaled down, to be safe.
    """
    try:
        value = float(expiry)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if value <= 0:
        return None
    if value > 1e12:
        value /= 1000
    return value


def token_refresh_delay(expiry: str | int | None, now: float) -> float:
    """Seconds until the next local-token pre-fetch: half the remaining validity.

    Bounded below by :data:`MIN_TOKEN_REFRESH_INTERVAL`, which also covers an
    expiry already in the past. The cloud only tells us when the token
    expires, not when it was issued, so "half its validity" is measured from
    now; each refresh halves what is left until the cloud hands out a new
    token, whose later expiry stretches the interval out again.
    """
    expires_at = parse_token_expiry(expiry)
    if expires_at is None:
        return DEFAULT_TOKEN_REFRESH_INTERVAL
    return max(MIN_TOKEN_REFRESH_INTERVAL, (expires_at - now) / 2)


def _describe(call: Any) -> str:
    """Name a LAN client call for the log, e.g. ``send_command('go_to_state')``."""
    if isinstance(call, functools.partial):
        args = ", ".join(
            [repr(a) for a in call.args]
            + [f"{k}={v!r}" for k, v in call.keywords.items()]
        )
        return f"{getattr(call.func, '__name__', 'command')}({args})"
    return getattr(call, "__name__", "command")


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

    def __init__(
        self,
        hass: HomeAssistant,
        client: SnooLocalDevice,
        refetch_token: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self._hass = hass
        self._client = client
        # Re-reads the local token from the cloud into ``client.token``. When
        # set, a failed command is retried once after calling it.
        self._refetch_token = refetch_token

    def _fail(self, call: Any, err: BaseException, what: str) -> None:
        _LOGGER.warning(
            "SNOO %s local %s %s: %s: %s (host %s, token %s)",
            self._client.sni,
            _describe(call),
            what,
            type(err).__name__,
            err,
            self._client.host,
            token_fingerprint(self._client.token),
        )

    async def _run(self, call: Any) -> None:
        try:
            await self._hass.async_add_executor_job(call)
            return
        except (SnooLocalError, OSError) as err:
            # The entities turn this into a generic "<name> failed" message and
            # drop the cause, so log it here where it is still known.
            self._fail(call, err, "failed")
            first = err
        if self._refetch_token is None:
            raise SnooCommandException(str(first)) from first

        # Retry once with a freshly fetched token. Both fingerprints are logged
        # so a success can be told apart: a changed token means the refetch
        # fixed it; an unchanged one means the retry alone (a transient
        # failure) did.
        old = self._client.token
        try:
            await self._refetch_token()
        except Exception as err:  # noqa: BLE001 - keep the original failure
            _LOGGER.warning(
                "SNOO %s could not re-fetch the local token, not retrying: "
                "%s: %s (token %s)",
                self._client.sni,
                type(err).__name__,
                err,
                token_fingerprint(old),
            )
            raise SnooCommandException(str(first)) from first
        new = self._client.token
        changed = "changed" if new != old else "UNCHANGED"
        _LOGGER.warning(
            "SNOO %s retrying command with re-fetched local token: old %s, "
            "new %s (%s)",
            self._client.sni,
            token_fingerprint(old),
            token_fingerprint(new),
            changed,
        )
        try:
            await self._hass.async_add_executor_job(call)
        except (SnooLocalError, OSError) as err:
            self._fail(call, err, f"retry failed too (token {changed})")
            raise SnooCommandException(str(err)) from err
        _LOGGER.warning(
            "SNOO %s retry succeeded (token %s: old %s, new %s)",
            self._client.sni,
            changed,
            token_fingerprint(old),
            token_fingerprint(new),
        )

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


class SnooCloudCommands:
    """Wraps ``python-snoo``'s :class:`Snoo` commands to log what they do.

    Same interface as :class:`SnooLocalCommands`. ``python-snoo`` raises a bare
    :class:`SnooCommandException` whose cause is the real error, and the
    entities discard both, so failures are logged here with that cause and a
    fingerprint of the cloud token the command was sent with.
    """

    def __init__(self, cloud: Snoo) -> None:
        self._cloud = cloud

    def _token(self) -> str:
        tokens = self._cloud.tokens
        return token_fingerprint(tokens.snoo if tokens else None)

    async def _run(self, name: str, device: SnooDevice, call: Any) -> None:
        _LOGGER.debug(
            "SNOO %s cloud command %s with token %s",
            device.serialNumber[:4],
            name,
            self._token(),
        )
        try:
            await call
        except SnooCommandException as err:
            _LOGGER.warning(
                "SNOO %s cloud command %s failed: %r (cause %r, token %s)",
                device.serialNumber[:4],
                name,
                err,
                err.__cause__,
                self._token(),
            )
            raise

    async def start_snoo(self, device: SnooDevice) -> None:
        """Start a soothing session."""
        await self._run("start_snoo", device, self._cloud.start_snoo(device))

    async def set_sticky_white_noise(self, device: SnooDevice, on: bool) -> None:
        """Turn sticky white noise (Sleepytime sounds) on or off."""
        await self._run(
            "set_sticky_white_noise",
            device,
            self._cloud.set_sticky_white_noise(device, on),
        )

    async def set_level(
        self, device: SnooDevice, level: Any, hold: bool = False
    ) -> None:
        """Go to a soothing level, optionally holding (level lock) at it."""
        await self._run(
            "set_level", device, self._cloud.set_level(device, level, hold)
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
        local: tuple[str, str, str] | None = None,
    ) -> None:
        """Set up Snoo Coordinator.

        ``local`` is ``(token, cert_fp, token_expiry)`` from the device's cloud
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
        self.snoo: Snoo | SnooCloudCommands | SnooLocalCommands = snoo
        self.cloud = snoo
        # The LAN name the SNOO advertises over mDNS is Snoo_<first 4 serial
        # digits>, and its TLS server name is <that>.local.
        mdns_id = device.serialNumber[:4]
        self.instance_name = f"Snoo_{mdns_id}"
        self._local_client: SnooLocalDevice | None = None
        self._token_expiry = ""
        self._token_refresh_unsub: CALLBACK_TYPE | None = None
        self._token_lock = asyncio.Lock()
        if local is not None:
            token, cert_fp, self._token_expiry = local
            _LOGGER.debug(
                "SNOO %s local token %s",
                self.instance_name,
                token_fingerprint(token),
            )
            self._local_client = SnooLocalDevice(
                host="",
                token=token,
                sni=f"{self.instance_name}.local",
                cert_fp=cert_fp,
            )
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._lan_probe_unsub: CALLBACK_TYPE | None = None

    async def setup(self) -> None:
        """Bring up the LAN channel if possible, else the cloud channel.

        Every way a device lands on a channel, here and when switching at
        runtime, logs at WARNING, so the active channel is visible even with
        the logger at WARNING (the default).
        """
        if self._local_client is None:
            _LOGGER.warning(
                "SNOO %s has no local credentials from the cloud; using the "
                "cloud channel",
                self.instance_name,
            )
            await self._setup_cloud()
            return
        # Keep the local token fresh whichever channel is in use, so a device
        # on the cloud can come back to the LAN with a valid token.
        self._schedule_token_refresh()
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
            _LOGGER.warning(
                "SNOO %s connected over the LAN (local channel)",
                self.instance_name,
            )
            return
        try:
            await self._setup_cloud()
        except BaseException:
            # Setup fails as a whole; don't leave the refresh timer behind.
            if self._token_refresh_unsub is not None:
                self._token_refresh_unsub()
                self._token_refresh_unsub = None
            raise
        self._schedule_lan_probe()

    async def _setup_cloud(self) -> None:
        """Subscribe over the cloud (``python-snoo`` over MQTT)."""
        self.snoo = SnooCloudCommands(self.cloud)
        self.cloud.start_subscribe(self.device, self.async_set_updated_data)
        # After we subscribe - get the status so that we have something to start
        # with. We only need to do this once. The device will auto update otherwise.
        await self.cloud.get_status(self.device)
        _LOGGER.info(
            "SNOO %s using the cloud channel", self.instance_name
        )

    def _stop_cloud_subscription(self) -> None:
        """Stop this device's cloud MQTT subscription, leaving the client up.

        python-snoo 0.8.3 has no per-device unsubscribe. ``start_subscribe``
        keeps the task in ``_mqtt_tasks`` and the callback in
        ``_mqtt_callbacks``, which its token reauthorization re-subscribes
        from, so drop the callback first and then cancel the task.
        """
        serial = self.device.serialNumber
        getattr(self.cloud, "_mqtt_callbacks", {}).pop(serial, None)
        task = getattr(self.cloud, "_mqtt_tasks", {}).pop(serial, None)
        if task is not None:
            task.cancel()

    async def _setup_local(self) -> None:
        """Resolve the device over mDNS, seed state, and start the LAN reader."""
        assert self._local_client is not None
        await self._async_resolve_host()
        raw = await self.hass.async_add_executor_job(self._local_client.get_state)
        self.async_set_updated_data(SnooData.from_dict(raw))
        self._start_local()

    def _start_local(self) -> None:
        """Send commands over the LAN and start the reader thread."""
        assert self._local_client is not None
        # Commands now go to the device directly instead of through the cloud.
        self.snoo = SnooLocalCommands(
            self.hass, self._local_client, self._async_refetch_local_token
        )
        self._thread = threading.Thread(
            target=self._run_stream,
            name=f"snoo_local_{self.device_unique_id}",
            daemon=True,
        )
        self._thread.start()

    @callback
    def _request_cloud_switch(self, failures: int, err: BaseException | None) -> None:
        """Called on the loop by the reader thread when it gives up on the LAN."""
        self.config_entry.async_create_background_task(
            self.hass,
            self._async_switch_to_cloud(failures, err),
            f"snoo_local switch {self.instance_name} to cloud",
        )

    async def _async_switch_to_cloud(
        self, failures: int, err: BaseException | None
    ) -> None:
        """Move a device whose LAN channel stopped working onto the cloud."""
        if self._stop.is_set():
            return
        _LOGGER.warning(
            "SNOO %s lost the LAN channel (%d reconnects failed, last error: "
            "%s); switching to the cloud channel",
            self.instance_name,
            failures,
            f"{type(err).__name__}: {err}" if err else "no state received",
        )
        # The reader thread has already returned.
        self._thread = None
        try:
            await self._setup_cloud()
        except Exception as cloud_err:  # noqa: BLE001 - keep probing the LAN
            _LOGGER.warning(
                "SNOO %s cloud channel setup failed too: %s: %s",
                self.instance_name,
                type(cloud_err).__name__,
                cloud_err,
            )
        self._schedule_lan_probe()

    def _schedule_lan_probe(self) -> None:
        """(Re)arm the timer that tries the LAN again while on the cloud."""
        if self._lan_probe_unsub is not None:
            self._lan_probe_unsub()
            self._lan_probe_unsub = None
        if self._stop.is_set() or self._local_client is None:
            return
        self._lan_probe_unsub = async_call_later(
            self.hass, LAN_PROBE_INTERVAL, self._async_lan_probe_due
        )

    async def _async_lan_probe_due(self, _now: Any) -> None:
        """Timer callback: switch back to the LAN if the device answers there."""
        self._lan_probe_unsub = None
        if self._stop.is_set() or self._local_client is None:
            return
        try:
            await self._async_resolve_host()
            try:
                raw = await self.hass.async_add_executor_job(
                    self._local_client.get_state
                )
            except SnooLocalNoStateError:
                # The device is there but sent nothing: perhaps it rejects the
                # token. Try once more with a re-fetched one, if it changed.
                old = self._local_client.token
                await self._async_refetch_local_token()
                if self._local_client.token == old:
                    raise
                raw = await self.hass.async_add_executor_job(
                    self._local_client.get_state
                )
            data = SnooData.from_dict(raw)
        except Exception as err:  # noqa: BLE001 - stay on the cloud, try later
            _LOGGER.debug(
                "SNOO %s still not reachable on the LAN: %s: %s",
                self.instance_name,
                type(err).__name__,
                err,
            )
            self._schedule_lan_probe()
            return
        if self._stop.is_set():
            return
        self._stop_cloud_subscription()
        self.async_set_updated_data(data)
        self._start_local()
        _LOGGER.warning(
            "SNOO %s reachable on the LAN again (host %s); switched back to the "
            "local channel",
            self.instance_name,
            self._local_client.host,
        )

    async def _async_refetch_local_token(self) -> None:
        """Re-read this SNOO's local token from the cloud into the LAN client.

        Used both by the scheduled pre-fetch and by a failed command's retry.
        Uses the cloud client's current IdToken (python-snoo keeps it
        refreshed). The reader thread picks the new token up on its next
        reconnect, since it reads ``client.token`` per connection. On success
        the next pre-fetch is rescheduled from the new expiry.
        """
        assert self._local_client is not None
        async with self._token_lock:
            tokens = self.cloud.tokens
            if tokens is None:
                raise SnooLocalError("no cloud tokens to fetch the local token with")
            devices = await self.hass.async_add_executor_job(
                fetch_devices, tokens.aws_id
            )
            for device in devices:
                if device.serial == self.device_unique_id:
                    break
            else:
                raise SnooLocalError(
                    f"{self.instance_name} has no local token in the account's "
                    "device list"
                )
            old = self._local_client.token
            _LOGGER.info(
                "SNOO %s re-fetched local token: old %s (expiry %s), new %s "
                "(expiry %s), %s; cert %s",
                self.instance_name,
                token_fingerprint(old),
                self._token_expiry or "<none>",
                token_fingerprint(device.local_token),
                device.token_expiry or "<none>",
                "changed" if device.local_token != old else "UNCHANGED",
                device.cert_fp or "<none>",
            )
            self._local_client.token = device.local_token
            self._token_expiry = device.token_expiry
            if device.cert_fp:
                self._local_client.cert_fp = device.cert_fp
        self._schedule_token_refresh()

    def _schedule_token_refresh(self, delay: float | None = None) -> None:
        """(Re)arm the local-token pre-fetch timer."""
        if self._token_refresh_unsub is not None:
            self._token_refresh_unsub()
            self._token_refresh_unsub = None
        if self._stop.is_set():
            return
        if delay is None:
            delay = token_refresh_delay(self._token_expiry, time.time())
        _LOGGER.info(
            "SNOO %s next local token refresh in %.1f h (token expiry %s)",
            self.instance_name,
            delay / 3600,
            self._token_expiry or "<none>",
        )
        self._token_refresh_unsub = async_call_later(
            self.hass, delay, self._async_token_refresh_due
        )

    async def _async_token_refresh_due(self, _now: Any) -> None:
        """Timer callback: pre-fetch the local token before it expires."""
        self._token_refresh_unsub = None
        try:
            await self._async_refetch_local_token()
        except Exception as err:  # noqa: BLE001 - try again later
            _LOGGER.warning(
                "SNOO %s scheduled local token refresh failed: %s: %s; "
                "retrying in %.1f h",
                self.instance_name,
                type(err).__name__,
                err,
                MIN_TOKEN_REFRESH_INTERVAL / 3600,
            )
            self._schedule_token_refresh(MIN_TOKEN_REFRESH_INTERVAL)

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
        failures = 0
        # A rejected token looks like any other failed attempt, so the token
        # is re-fetched once per run of failures before giving up on the LAN.
        token_refetched = False
        while not self._stop.is_set():
            # Re-resolve first so a DHCP change is picked up on reconnect.
            self._resolve_host_blocking()
            got_event = False
            last_error: BaseException | None = None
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
                    got_event = True
                    self.hass.loop.call_soon_threadsafe(
                        self.async_set_updated_data, data
                    )
            except (SnooLocalError, OSError) as err:
                # OSError covers a refused or timed-out connect and a read
                # failed by TCP keepalive.
                last_error = err
                self.hass.loop.call_soon_threadsafe(self.async_set_update_error, err)
            except Exception as err:  # noqa: BLE001 - never let the reader thread die
                last_error = err
                _LOGGER.exception("Unexpected error in SNOO state stream")
            if self._stop.is_set():
                break
            failures = 0 if got_event else failures + 1
            if got_event:
                token_refetched = False
            if failures:
                _LOGGER.debug(
                    "SNOO %s LAN stream attempt %d/%d failed: %s",
                    self.instance_name,
                    failures,
                    LAN_FAILURES_BEFORE_CLOUD,
                    last_error or "no state received",
                )
            if failures >= LAN_FAILURES_BEFORE_CLOUD and not token_refetched:
                token_refetched = True
                if self._refetch_token_from_thread():
                    _LOGGER.info(
                        "SNOO %s got a new local token from the cloud; trying "
                        "the LAN again with it",
                        self.instance_name,
                    )
                    failures -= 1
                    continue
            if failures >= LAN_FAILURES_BEFORE_CLOUD:
                self.hass.loop.call_soon_threadsafe(
                    self._request_cloud_switch, failures, last_error
                )
                return
            if self._stop.wait(RECONNECT_DELAY):
                break

    def _refetch_token_from_thread(self) -> bool:
        """Reader thread: re-fetch the local token; True if it changed."""
        assert self._local_client is not None
        old = self._local_client.token
        try:
            asyncio.run_coroutine_threadsafe(
                self._async_refetch_local_token(), self.hass.loop
            ).result(TOKEN_REFETCH_TIMEOUT)
        except Exception as err:  # noqa: BLE001 - fall through to the cloud
            _LOGGER.debug(
                "SNOO %s could not re-fetch the local token: %s: %s",
                self.instance_name,
                type(err).__name__,
                err,
            )
            return False
        return self._local_client.token != old

    async def async_shutdown(self) -> None:
        """Stop the LAN reader (if any), then tear the coordinator down."""
        self._stop.set()
        if self._token_refresh_unsub is not None:
            self._token_refresh_unsub()
            self._token_refresh_unsub = None
        if self._lan_probe_unsub is not None:
            self._lan_probe_unsub()
            self._lan_probe_unsub = None
        if self._thread is not None:
            await self.hass.async_add_executor_job(self._thread.join, 5.0)
        await super().async_shutdown()
