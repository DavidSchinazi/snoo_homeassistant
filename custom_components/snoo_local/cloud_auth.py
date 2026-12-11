"""Keep the cloud sign-in fresh for one config entry.

python-snoo 0.8.3 schedules its own Cognito token refresh, but if that refresh
fails once (for example the network is down for a moment) it logs the error and
never schedules another, so the tokens expire and stay expired until the entry
is reloaded. This module takes the job over: after every sign-in it cancels
python-snoo's timer and runs its own, which retries with backoff on failure and
signs in again from scratch when the refresh token itself is refused.

It reuses python-snoo's own ``authorize`` and ``refresh_tokens`` calls, so the
client's ``tokens`` stay the single source of truth for the MQTT connection,
the cloud commands and the local-token fetch.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

from python_snoo.containers import AuthorizationInfo
from python_snoo.exceptions import InvalidSnooAuth, SnooAuthException
from python_snoo.snoo import Snoo

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant
from homeassistant.helpers.event import async_call_later

from .snoo_local import token_fingerprint

_LOGGER = logging.getLogger(__name__)

# Refresh this long before the IdToken expires.
REFRESH_MARGIN = 600.0
# Never schedule a refresh sooner than this (also covers a token already past
# its expiry, or one whose expiry can't be read).
MIN_REFRESH_DELAY = 60.0
# Used when the IdToken's expiry can't be read. Happiest Baby's are valid for
# 3 h; refreshing early costs nothing.
DEFAULT_REFRESH_DELAY = 45 * 60.0
# Delays between attempts after a failed refresh; the last repeats forever.
RETRY_DELAYS = (30.0, 60.0, 120.0, 300.0)


def jwt_expiry(token: str | None) -> float | None:
    """Return a JWT's ``exp`` claim as unix seconds, or ``None``.

    The signature isn't checked: this only decides when to refresh.
    """
    if not token:
        return None
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        exp = json.loads(base64.urlsafe_b64decode(payload))["exp"]
        return float(exp)
    except (IndexError, KeyError, TypeError, ValueError):
        return None


def refresh_delay(id_token: str | None, now: float) -> float:
    """Seconds until the next refresh: :data:`REFRESH_MARGIN` before expiry."""
    expires_at = jwt_expiry(id_token)
    if expires_at is None:
        return DEFAULT_REFRESH_DELAY
    return max(MIN_REFRESH_DELAY, expires_at - now - REFRESH_MARGIN)


class SnooCloudAuth:
    """Owns the refresh schedule of one python-snoo client's tokens."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, cloud: Snoo) -> None:
        self._hass = hass
        self._entry = entry
        self.cloud = cloud
        self._lock = asyncio.Lock()
        self._unsub: CALLBACK_TYPE | None = None
        self._failures = 0
        self._stopped = False
        self._listeners: list[Callable[[], Awaitable[Any]]] = []

    def add_listener(self, listener: Callable[[], Awaitable[Any]]) -> None:
        """Call ``listener`` after every refresh or sign-in that succeeds.

        Coordinators use this to reconnect their cloud subscription with the
        new token, as python-snoo's own refresh did.
        """
        self._listeners.append(listener)

    def _cancel_library_refresh(self) -> None:
        """Stop python-snoo's own refresh timer, which this class replaces."""
        task = getattr(self.cloud, "reauth_task", None)
        if task is not None:
            task.cancel()
            self.cloud.reauth_task = None

    async def async_authorize(self) -> AuthorizationInfo:
        """Sign in with the password and start the refresh schedule.

        Raises what python-snoo's ``authorize`` raises.
        """
        tokens = await self.cloud.authorize()
        self._cancel_library_refresh()
        self._schedule()
        return tokens

    async def async_refresh(self, reason: str) -> None:
        """Refresh the tokens now; sign in again if the refresh is refused.

        Concurrent callers share one refresh. On success the schedule is
        rearmed and the listeners run; on failure the error is raised and the
        schedule is left to the caller (the timer retries with backoff).
        """
        if self._lock.locked():
            # Someone is already refreshing: wait for them and use the result.
            async with self._lock:
                return
        async with self._lock:
            old = self.cloud.tokens.aws_id if self.cloud.tokens else None
            try:
                await self.cloud.refresh_tokens()
                how = "refreshed"
            except (InvalidSnooAuth, SnooAuthException) as err:
                # The refresh token was refused (or is missing): sign in again.
                _LOGGER.warning(
                    "SNOO cloud token refresh refused (%s: %s); signing in again",
                    type(err).__name__,
                    err,
                )
                await self.cloud.authorize()
                self._cancel_library_refresh()
                how = "signed in again"
            new = self.cloud.tokens.aws_id if self.cloud.tokens else None
            self._failures = 0
            _LOGGER.info(
                "SNOO cloud tokens %s (%s): IdToken old %s, new %s, expires %s",
                how,
                reason,
                token_fingerprint(old),
                token_fingerprint(new),
                jwt_expiry(new) or "<unknown>",
            )
            self._schedule()
        for listener in list(self._listeners):
            try:
                await listener()
            except Exception:  # noqa: BLE001 - one listener must not stop others
                _LOGGER.exception("SNOO cloud token listener failed")

    def _schedule(self, delay: float | None = None) -> None:
        if self._unsub is not None:
            self._unsub()
            self._unsub = None
        if self._stopped:
            return
        if delay is None:
            tokens = self.cloud.tokens
            delay = refresh_delay(tokens.aws_id if tokens else None, time.time())
        _LOGGER.debug("SNOO cloud token refresh in %.0f s", delay)
        self._unsub = async_call_later(self._hass, delay, self._async_due)

    async def _async_due(self, _now: Any) -> None:
        self._unsub = None
        if self._stopped:
            return
        try:
            await self.async_refresh("scheduled")
        except Exception as err:  # noqa: BLE001 - retry with backoff, forever
            delay = RETRY_DELAYS[min(self._failures, len(RETRY_DELAYS) - 1)]
            self._failures += 1
            _LOGGER.warning(
                "SNOO cloud token refresh failed (attempt %d): %s: %s; "
                "retrying in %.0f s",
                self._failures,
                type(err).__name__,
                err,
                delay,
            )
            if isinstance(err, InvalidSnooAuth):
                # The password itself was refused: ask the user for a new one,
                # but keep retrying in case it was a transient refusal.
                self._entry.async_start_reauth(self._hass)
            self._schedule(delay)

    def stop(self) -> None:
        """Stop refreshing (on unload)."""
        self._stopped = True
        if self._unsub is not None:
            self._unsub()
            self._unsub = None
