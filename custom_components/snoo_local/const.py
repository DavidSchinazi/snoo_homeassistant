"""Constants for the local SNOO integration."""

from __future__ import annotations

import logging

from homeassistant.const import Platform

# The domain is "snoo_local", not "snoo", so it keeps its own namespace:
# sharing the "snoo" domain with another component would mean contending over
# the same config entries across the whole Home Assistant instance.
DOMAIN = "snoo_local"

LOGGER = logging.getLogger(__package__)

PLATFORMS: list[Platform] = [Platform.SELECT, Platform.SENSOR, Platform.SWITCH]

MANUFACTURER = "Happiest Baby"
MODEL = "SNOO Smart Sleeper"

# CONF_USERNAME + CONF_PASSWORD (from homeassistant.const) are the only entry
# data: the account credentials are stored and re-authenticated at every
# startup. Each device's local token, cert fingerprint and mDNS name are
# fetched fresh from the cloud at setup, never persisted.

# Soothing level: map between the device's state-machine state names, the
# select entity's option strings, the argument the local client's set_level
# expects, and the state name the cloud client's set_level expects.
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
# The cloud client goes by the device's own state names (BASELINE, LEVEL1, …).
LEVEL_OPTION_TO_STATE: dict[str, str] = {
    option: state for state, option in LEVEL_STATE_TO_OPTION.items()
}
LEVEL_OPTIONS: list[str] = list(LEVEL_OPTION_TO_ARG)
