"""Local SNOO Smart Sleeper integration for Home Assistant.

Follows the core ``snoo`` hub model: one config entry per Happiest Baby account,
owning a ``dict[serial, SnooLocalCoordinator]`` of per-device coordinators.
Authentication mirrors core — the stored username and password authenticate
against the cloud at startup — but that one cloud round-trip is used only to read
each device's ``localConnection`` details (a long-lived local token + cert
fingerprint). All state and commands then go over the LAN via the on-device
HTTPS API (see :mod:`.snoo_local`); nothing cloud-derived is persisted.

Because prod and debug SNOOs can live on separate accounts, an entry built from
one account's credentials only ever sees that account's devices — so signing in
with the debug account cannot reach a SNOO on another account.
"""

from __future__ import annotations

from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady

from .const import LOGGER, PLATFORMS
from .coordinator import SnooLocalConfigEntry, SnooLocalCoordinator
from .snoo_local import (
    SnooAuthError,
    SnooLocalDevice,
    SnooLocalError,
    cognito_login,
    fetch_devices,
)


async def async_setup_entry(
    hass: HomeAssistant, entry: SnooLocalConfigEntry
) -> bool:
    """Set up all SNOOs on an account from a config entry."""
    # Authenticate with the stored credentials and read the account's devices
    # fresh — the same cloud round-trip core makes at startup. A credential
    # failure raises ConfigEntryAuthFailed, which starts the reauth flow.
    try:
        auth = await hass.async_add_executor_job(
            cognito_login, entry.data[CONF_USERNAME], entry.data[CONF_PASSWORD]
        )
        devices = await hass.async_add_executor_job(fetch_devices, auth["IdToken"])
    except SnooAuthError as err:
        raise ConfigEntryAuthFailed(str(err)) from err

    if not devices:
        raise ConfigEntryNotReady("No locally-controllable SNOO on this account yet")

    coordinators: dict[str, SnooLocalCoordinator] = {}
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
            # A device that's offline right now shouldn't block the others.
            LOGGER.warning(
                "SNOO %s is not reachable on the LAN yet: %s",
                device.instance_name,
                err,
            )
            continue
        coordinators[device.serial] = coordinator

    if not coordinators:
        raise ConfigEntryNotReady("No SNOO on this account is reachable on the LAN")

    entry.runtime_data = coordinators
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(
    hass: HomeAssistant, entry: SnooLocalConfigEntry
) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        for coordinator in entry.runtime_data.values():
            await coordinator.async_shutdown()
    return unload_ok
