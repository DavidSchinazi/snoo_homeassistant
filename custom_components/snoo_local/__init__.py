"""Local SNOO Smart Sleeper integration for Home Assistant.

Controls a SNOO entirely over the LAN via its on-device HTTPS API (see
:mod:`.snoo_local`), contacting Happiest Baby's cloud only once, at setup, to
mint the long-lived local token.
"""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady

from .const import CONF_CERT_FP, CONF_INSTANCE, CONF_SNI, CONF_TOKEN, PLATFORMS
from .coordinator import SnooLocalCoordinator
from .snoo_local import SnooLocalDevice, SnooLocalError

type SnooLocalConfigEntry = ConfigEntry[SnooLocalCoordinator]


async def async_setup_entry(
    hass: HomeAssistant, entry: SnooLocalConfigEntry
) -> bool:
    """Set up a SNOO from a config entry."""
    instance_name = entry.data[CONF_INSTANCE]
    # Host is left empty here; the coordinator resolves it from the mDNS
    # instance name at setup (and again on every reconnect).
    device = SnooLocalDevice(
        host="",
        token=entry.data[CONF_TOKEN],
        sni=entry.data[CONF_SNI],
        cert_fp=entry.data.get(CONF_CERT_FP, ""),
    )
    coordinator = SnooLocalCoordinator(hass, entry, device, instance_name)
    try:
        await coordinator.async_setup()
    except SnooLocalError as err:
        raise ConfigEntryNotReady(f"Cannot reach SNOO {instance_name}: {err}") from err

    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(
    hass: HomeAssistant, entry: SnooLocalConfigEntry
) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        await entry.runtime_data.async_shutdown()
    return unload_ok
