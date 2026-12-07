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

# Credentials deliberately mirror the core `snoo` integration exactly:
# CONF_USERNAME + CONF_PASSWORD (from homeassistant.const) are the only entry
# data, stored and re-authenticated at every startup, so this stays a minimal
# delta over core for a future upstream PR. Each device's local token, cert
# fingerprint and mDNS name are fetched fresh from the cloud at setup, never
# persisted.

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
