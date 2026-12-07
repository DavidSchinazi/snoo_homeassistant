"""Local SNOO Smart Sleeper integration for Home Assistant.

This component controls a SNOO entirely over the LAN via its on-device HTTPS
API (see :mod:`.snoo_local`), contacting Happiest Baby's cloud only once to
mint the long-lived local token.

Foundation stage: the vendored :mod:`.snoo_local` client is complete and
proven. The Home Assistant wiring (config flow, update coordinator, and the
entity platforms) is built on top of it in subsequent steps.
"""

from __future__ import annotations

from .const import DOMAIN  # noqa: F401
