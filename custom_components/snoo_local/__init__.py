"""The Happiest Baby Snoo (local) integration.

Setup logs in to the Happiest Baby account and then makes one extra cloud call
to read each device's ``localConnection`` block (the long-lived on-device token
and public-key pin); those are handed to the coordinator, which uses them to
reach the bassinet directly over the LAN and falls back to the cloud if it
cannot. Fetching them is best effort: if it fails, every device uses the cloud.
"""

import asyncio
import logging

from python_snoo.exceptions import InvalidSnooAuth, SnooAuthException, SnooDeviceError
from python_snoo.snoo import Snoo

from homeassistant.const import CONF_PASSWORD, CONF_USERNAME, Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .baby_settings import SnooBabySettings
from .cloud_auth import SnooCloudAuth
from .const import DOMAIN
from .coordinator import SnooConfigEntry, SnooCoordinator, SnooSettingsCoordinator
from .snoo_local import SnooAuthError, fetch_devices, token_fingerprint

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.EVENT,
    Platform.SELECT,
    Platform.SENSOR,
    Platform.SWITCH,
]


async def _async_local_tokens(
    hass: HomeAssistant, id_token: str
) -> dict[str, tuple[str, str, str]]:
    """Return ``{serial: (local_token, cert_fp, token_expiry)}`` per SNOO.

    Best effort: any failure returns an empty mapping, so every device falls
    back to the cloud. Uses the same Cognito IdToken and devices endpoint the
    cloud client already uses, so it needs no second login.
    """
    try:
        devices = await hass.async_add_executor_job(fetch_devices, id_token)
    except SnooAuthError as err:
        _LOGGER.warning(
            "Could not fetch SNOO local-connection tokens (%s); using the cloud",
            err,
        )
        return {}
    for device in devices:
        _LOGGER.debug(
            "SNOO %s local token %s (expiry %s)",
            device.instance_name,
            token_fingerprint(device.local_token),
            device.token_expiry or "<none>",
        )
    return {
        device.serial: (device.local_token, device.cert_fp, device.token_expiry)
        for device in devices
    }


async def async_setup_entry(hass: HomeAssistant, entry: SnooConfigEntry) -> None:
    """Set up Happiest Baby Snoo from a config entry."""

    snoo = Snoo(
        email=entry.data[CONF_USERNAME],
        password=entry.data[CONF_PASSWORD],
        clientsession=async_get_clientsession(hass),
    )

    # Signs in and keeps the cloud tokens fresh (python-snoo's own refresh
    # stops for good after a single failure).
    auth = SnooCloudAuth(hass, entry, snoo)
    try:
        tokens = await auth.async_authorize()
    except InvalidSnooAuth as ex:
        raise ConfigEntryAuthFailed(
            translation_domain=DOMAIN, translation_key="invalid_auth"
        ) from ex
    except SnooAuthException as ex:
        raise ConfigEntryNotReady from ex
    entry.async_on_unload(auth.stop)
    _LOGGER.debug(
        "Snoo cloud authorized for %s: snoo token %s, AWS id %s, access %s, "
        "refresh %s",
        entry.title,
        token_fingerprint(tokens.snoo),
        token_fingerprint(tokens.aws_id),
        token_fingerprint(tokens.aws_access),
        token_fingerprint(tokens.aws_refresh),
    )
    try:
        devices = await snoo.get_devices()
    except SnooDeviceError as ex:
        raise ConfigEntryNotReady from ex
    local_tokens = await _async_local_tokens(hass, tokens.aws_id)
    coordinators: dict[str, SnooCoordinator] = {}
    tasks = []
    for device in devices:
        coordinator = SnooCoordinator(
            hass,
            entry,
            device,
            snoo,
            local=local_tokens.get(device.serialNumber),
            auth=auth,
        )
        coordinators[device.serialNumber] = coordinator
        tasks.append(coordinator.setup())
    await asyncio.gather(*tasks)
    for coordinator in coordinators.values():
        if coordinator.device.babyIds:
            coordinator.settings = SnooSettingsCoordinator(
                hass,
                entry,
                coordinator,
                SnooBabySettings(
                    snoo, coordinator.device.babyIds[0], auth.async_refresh
                ),
            )
    # Best effort: a failed first read leaves the settings entities
    # unavailable until a later poll succeeds; it doesn't fail the setup.
    await asyncio.gather(
        *(
            coordinator.settings.async_refresh()
            for coordinator in coordinators.values()
            if coordinator.settings is not None
        )
    )
    entry.runtime_data = coordinators
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)


async def async_unload_entry(hass: HomeAssistant, entry: SnooConfigEntry) -> None:
    """Unload a config entry."""
    coordinators = list(entry.runtime_data.values())
    # Stop any LAN reader threads before tearing anything else down.
    await asyncio.gather(
        *(coordinator.async_shutdown() for coordinator in coordinators),
        return_exceptions=True,
    )
    # Every coordinator shares one cloud client; disconnect it once.
    if coordinators:
        try:
            await coordinators[0].cloud.disconnect()
        except Exception as err:  # noqa: BLE001 - best-effort disconnect
            _LOGGER.warning("Failed to disconnect from the Snoo cloud: %s", err)
    await hass.config_entries.async_unload_platforms_or_raise(entry, PLATFORMS)
