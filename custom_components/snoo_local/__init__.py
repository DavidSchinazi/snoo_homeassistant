"""Local SNOO Smart Sleeper integration for Home Assistant.

One config entry per Happiest Baby account, owning a
``dict[serial, SnooCoordinator]`` of per-device coordinators. The stored
username and password authenticate against the cloud at startup; that cloud
round-trip reads each device's ``localConnection`` details (a long-lived local
token + cert fingerprint) so state and commands can go straight to the SNOO
over the LAN (see :mod:`.snoo_local`).

When a SNOO can't be reached on the LAN, that device falls back to driving it
through the Happiest Baby cloud instead (see :mod:`.cloud`), so the integration
keeps working whether or not the device is locally reachable. The logs say,
per device, which channel is in use.

Because prod and debug SNOOs can live on separate accounts, an entry built from
one account's credentials only ever sees that account's devices — so signing in
with the debug account cannot reach a SNOO on another account.
"""

from __future__ import annotations

from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import LOGGER, PLATFORMS
from .coordinator import (
    SnooConfigEntry,
    SnooCoordinator,
    SnooLocalCoordinator,
    SnooRuntimeData,
)
from .snoo_local import (
    SnooAuthError,
    SnooDevice,
    SnooLocalDevice,
    SnooLocalError,
    cognito_login,
    fetch_devices,
)


async def async_setup_entry(hass: HomeAssistant, entry: SnooConfigEntry) -> bool:
    """Set up all SNOOs on an account, each over LAN or (if offline) the cloud."""
    # Authenticate with the stored credentials and read the account's devices.
    # A credential failure raises ConfigEntryAuthFailed, starting the reauth flow.
    try:
        auth = await hass.async_add_executor_job(
            cognito_login, entry.data[CONF_USERNAME], entry.data[CONF_PASSWORD]
        )
        devices = await hass.async_add_executor_job(fetch_devices, auth["IdToken"])
    except SnooAuthError as err:
        raise ConfigEntryAuthFailed(str(err)) from err

    if not devices:
        raise ConfigEntryNotReady("No locally-controllable SNOO on this account yet")

    coordinators: dict[str, SnooCoordinator] = {}
    needs_cloud: list[SnooDevice] = []
    for device in devices:
        # Address is resolved from the mDNS instance name by the coordinator.
        client = SnooLocalDevice(
            host="",
            token=device.local_token,
            sni=device.sni,
            cert_fp=device.cert_fp,
        )
        coordinator = SnooLocalCoordinator(hass, entry, device, client)
        try:
            await coordinator.async_setup()
        except SnooLocalError as err:
            LOGGER.warning(
                "SNOO %s not reachable on the LAN (%s); will try the cloud",
                device.instance_name,
                err,
            )
            needs_cloud.append(device)
            continue
        LOGGER.info("SNOO %s connected over the LAN (local channel)", device.instance_name)
        coordinators[device.serial] = coordinator

    snoo = None
    if needs_cloud:
        snoo = await _async_add_cloud_fallbacks(hass, entry, needs_cloud, coordinators)

    if not coordinators:
        raise ConfigEntryNotReady(
            "No SNOO on this account is reachable over the LAN or the cloud"
        )

    entry.runtime_data = SnooRuntimeData(coordinators=coordinators, snoo=snoo)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def _async_add_cloud_fallbacks(
    hass: HomeAssistant,
    entry: SnooConfigEntry,
    devices: list[SnooDevice],
    coordinators: dict[str, SnooCoordinator],
) -> object | None:
    """Bring up cloud coordinators for devices not reachable on the LAN.

    Returns the shared ``python-snoo`` client (to disconnect on unload), or
    ``None`` if the cloud channel couldn't be established at all. Adds a cloud
    coordinator to ``coordinators`` for each device it manages to reach.
    """
    # Imported lazily: python-snoo is only needed when a fallback happens.
    from python_snoo.exceptions import InvalidSnooAuth, SnooAuthException
    from python_snoo.snoo import Snoo

    from .cloud import SnooCloudCoordinator

    session = async_get_clientsession(hass)
    snoo = Snoo(entry.data[CONF_USERNAME], entry.data[CONF_PASSWORD], session)
    try:
        await snoo.authorize()
        cloud_devices = await snoo.get_devices()
    except (InvalidSnooAuth, SnooAuthException) as err:
        LOGGER.warning("SNOO cloud fallback unavailable (auth failed): %s", err)
        return None
    except Exception as err:  # noqa: BLE001 - cloud is best-effort; never kill setup
        LOGGER.warning("SNOO cloud fallback unavailable: %s", err)
        return None

    by_serial = {dev.serialNumber: dev for dev in cloud_devices}
    for device in devices:
        cloud_device = by_serial.get(device.serial)
        if cloud_device is None:
            LOGGER.warning(
                "SNOO %s was not found in the cloud account; leaving it offline",
                device.instance_name,
            )
            continue
        coordinator = SnooCloudCoordinator(hass, entry, device, snoo, cloud_device)
        try:
            await coordinator.async_setup()
        except Exception as err:  # noqa: BLE001 - one device failing isn't fatal
            LOGGER.warning(
                "SNOO %s not reachable over the cloud either: %s",
                device.instance_name,
                err,
            )
            continue
        LOGGER.warning(
            "SNOO %s not reachable on the LAN; using the cloud channel instead",
            device.instance_name,
        )
        coordinators[device.serial] = coordinator
    return snoo


async def async_unload_entry(hass: HomeAssistant, entry: SnooConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        data = entry.runtime_data
        for coordinator in data.coordinators.values():
            await coordinator.async_shutdown()
        if data.snoo is not None:
            await data.snoo.disconnect()
    return unload_ok
