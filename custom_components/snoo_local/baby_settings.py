"""Read and change a SNOO's settings in the Happiest Baby cloud.

The app's settings (volumes, motion limiter, responsiveness, ...) are stored on
the cloud's baby record, not on the bassinet, and the SNOO's local API has no
command for them. ``GET /us/me/v10/babies/{id}`` returns them under
``settings``; ``PATCH`` on the same URL with a partial ``{"settings": {...}}``
saves them, and a running SNOO applies the change within seconds. The SNOO
reports nothing back about it, so the current values are read from the cloud.

Settings that need a subscription are validated but silently not saved on an
account without one: the PATCH answers 200 with the old value. A write is
therefore checked against the record the cloud sends back.

python-snoo 0.8.3 can read the baby record but not write it; this belongs in
its ``Baby`` class.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable
from typing import Any

import aiohttp
from python_snoo.snoo import Snoo

_LOGGER = logging.getLogger(__name__)

BABY_URL = "https://api-us-east-1-prod.happiestbaby.com/us/me/v10/babies/{baby_id}"
REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=20)

# Values the cloud accepts, from its validation errors (2026-12-11).
MINIMAL_LEVEL_VOLUMES = ("lvl-off", "lvl-2", "lvl-1", "lvl0", "lvl+1", "lvl+2")
SOOTHING_LEVEL_VOLUMES = ("lvl-off", "lvl0", "lvl+1", "lvl+2")


class SnooSettingsError(Exception):
    """Reading or saving a setting failed."""


class SnooBabySettings:
    """The settings of one baby record, through a python-snoo client's tokens.

    ``refresh_auth`` is called once when the cloud refuses the IdToken (401),
    and the request is retried with the refreshed token.
    """

    def __init__(
        self,
        snoo: Snoo,
        baby_id: str,
        refresh_auth: Callable[[str], Awaitable[None]] | None = None,
    ) -> None:
        self.snoo = snoo
        self.baby_id = baby_id
        self.url = BABY_URL.format(baby_id=baby_id)
        self._refresh_auth = refresh_auth

    async def _request(self, method: str, body: dict[str, Any] | None = None) -> dict:
        for attempt in (1, 2):
            tokens = self.snoo.tokens
            if tokens is None:
                raise SnooSettingsError("not signed in to the cloud")
            headers = self.snoo.generate_snoo_auth_headers(tokens.aws_id)
            try:
                async with self.snoo.session.request(
                    method, self.url, json=body, headers=headers, timeout=REQUEST_TIMEOUT
                ) as resp:
                    text = await resp.text()
                    status = resp.status
            except (aiohttp.ClientError, TimeoutError) as err:
                raise SnooSettingsError(f"{method} baby settings: {err!r}") from err
            if status == 401 and attempt == 1 and self._refresh_auth is not None:
                _LOGGER.info("Cloud refused the token for the baby settings; refreshing")
                try:
                    await self._refresh_auth("baby settings got 401")
                except Exception as err:  # noqa: BLE001 - reported below
                    raise SnooSettingsError(f"token refresh failed: {err!r}") from err
                continue
            if status != 200:
                raise SnooSettingsError(f"{method} baby settings: {status} {text[:300]}")
            try:
                record = json.loads(text)
            except ValueError as err:
                raise SnooSettingsError(f"{method} baby settings: bad JSON") from err
            settings = record.get("settings") if isinstance(record, dict) else None
            if not isinstance(settings, dict):
                raise SnooSettingsError(f"{method} baby settings: no settings in reply")
            return settings
        raise SnooSettingsError(f"{method} baby settings: still refused after refresh")

    async def async_get(self) -> dict[str, Any]:
        """Return the current settings."""
        return await self._request("GET")

    async def async_set(self, changes: dict[str, Any]) -> dict[str, Any]:
        """Save ``changes`` and return the settings as the cloud now has them.

        Raises :class:`SnooSettingsError` if the cloud answers but didn't save
        a value, which is what it does for a subscription-only setting.
        """
        settings = await self._request("PATCH", {"settings": changes})
        unsaved = {k: v for k, v in changes.items() if settings.get(k) != v}
        if unsaved:
            raise SnooSettingsError(
                f"cloud did not save {unsaved} "
                f"(now {({k: settings.get(k) for k in unsaved})}); "
                "it may need a subscription"
            )
        _LOGGER.debug("Saved baby settings %s", changes)
        return settings

