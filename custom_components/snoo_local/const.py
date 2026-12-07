"""Constants for the local SNOO integration."""

from __future__ import annotations

import logging

from homeassistant.const import Platform

# Deliberately NOT "snoo": a custom component named "snoo" would shadow the
# built-in SNOO integration for the whole HA instance and hijack its config
# entries. "snoo_local" coexists alongside the core integration instead.
DOMAIN = "snoo_local"

LOGGER = logging.getLogger(__package__)

PLATFORMS: list[Platform] = [Platform.SELECT, Platform.SENSOR, Platform.SWITCH]

MANUFACTURER = "Happiest Baby"
MODEL = "SNOO Smart Sleeper"

# Config-entry / config-flow keys.
CONF_EMAIL = "email"
CONF_PASSWORD = "password"
CONF_REFRESH_TOKEN = "refresh_token"
CONF_TOKEN = "token"
CONF_TOKEN_EXPIRY = "token_expiry"
CONF_CERT_FP = "cert_fp"
CONF_SERIAL = "serial"
# The device's stable mDNS instance name (e.g. "Snoo_3286"); its LAN IP is
# resolved from this at runtime, so no address is stored.
CONF_INSTANCE = "instance"
CONF_SNI = "sni"

# Soothing level: map between the device's state-machine state names, the
# select entity's option strings, and the argument SnooLocalDevice.set_level
# expects.
LEVEL_STATE_TO_OPTION: dict[str, str] = {
    "BASELINE": "baseline",
    "LEVEL1": "level1",
    "LEVEL2": "level2",
    "LEVEL3": "level3",
    "LEVEL4": "level4",
}
LEVEL_OPTION_TO_ARG: dict[str, str] = {
    "baseline": "baseline",
    "level1": "1",
    "level2": "2",
    "level3": "3",
    "level4": "4",
}
LEVEL_OPTIONS: list[str] = list(LEVEL_OPTION_TO_ARG)
