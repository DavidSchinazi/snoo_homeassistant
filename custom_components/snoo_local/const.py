"""Constants for the local SNOO integration."""

# Deliberately NOT "snoo": a custom component named "snoo" would shadow the
# built-in SNOO integration for the whole HA instance and hijack its config
# entries. "snoo_local" coexists alongside the core integration instead.
DOMAIN = "snoo_local"

# Config-entry / config-flow keys.
CONF_EMAIL = "email"
CONF_REFRESH_TOKEN = "refresh_token"
CONF_HOST = "host"
CONF_TOKEN = "token"
CONF_CERT_FP = "cert_fp"
CONF_SERIAL = "serial"
CONF_DEVICE_ID = "device_id"
CONF_SNI = "sni"
