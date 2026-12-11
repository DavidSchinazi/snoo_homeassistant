"""Tests for the cloud sign-in refresh that replaces python-snoo's own."""

from __future__ import annotations

import asyncio
import base64
import json

import pytest

pytest.importorskip("python_snoo")
pytest.importorskip("homeassistant")

from python_snoo.containers import AuthorizationInfo  # noqa: E402
from python_snoo.exceptions import InvalidSnooAuth  # noqa: E402

from custom_components.snoo_local import cloud_auth  # noqa: E402
from custom_components.snoo_local.cloud_auth import (  # noqa: E402
    DEFAULT_REFRESH_DELAY,
    MIN_REFRESH_DELAY,
    REFRESH_MARGIN,
    RETRY_DELAYS,
    SnooCloudAuth,
    jwt_expiry,
    refresh_delay,
)


def _jwt(exp: int) -> str:
    payload = base64.urlsafe_b64encode(json.dumps({"exp": exp}).encode()).rstrip(b"=")
    return f"eyJhbGciOiJSUzI1NiJ9.{payload.decode()}.signature"


def _tokens(exp: int, tag: str = "a") -> AuthorizationInfo:
    return AuthorizationInfo(
        snoo=f"snoo-{tag}", aws_access=f"access-{tag}", aws_id=_jwt(exp), aws_refresh=f"refresh-{tag}"
    )


def test_jwt_expiry_reads_the_exp_claim() -> None:
    assert jwt_expiry(_jwt(1796947200)) == 1796947200


@pytest.mark.parametrize("token", [None, "", "not-a-jwt", "a.!!!.c", _jwt(0)[:20]])
def test_jwt_expiry_of_garbage_is_none(token) -> None:  # noqa: ANN001
    assert jwt_expiry(token) is None


def test_refresh_delay_leaves_a_margin() -> None:
    assert refresh_delay(_jwt(10_000), 1_000) == 10_000 - 1_000 - REFRESH_MARGIN


def test_refresh_delay_of_an_expired_token_is_the_minimum() -> None:
    assert refresh_delay(_jwt(1_000), 5_000) == MIN_REFRESH_DELAY


def test_refresh_delay_without_expiry_uses_the_default() -> None:
    assert refresh_delay("garbage", 5_000) == DEFAULT_REFRESH_DELAY


class _FakeCloud:
    """python-snoo's Snoo, as far as the refresh uses it."""

    def __init__(self, refresh_errors: list[BaseException] | None = None) -> None:
        self.tokens = _tokens(2_000_000_000, "old")
        self.refresh_errors = list(refresh_errors or [])
        self.authorize_errors: list[BaseException] = []
        self.calls: list[str] = []
        self.reauth_task = _FakeTask()

    async def refresh_tokens(self) -> int:
        self.calls.append("refresh")
        await asyncio.sleep(0)  # let a concurrent caller in
        if self.refresh_errors:
            raise self.refresh_errors.pop(0)
        self.tokens = _tokens(2_000_000_000, "refreshed")
        return 10800

    async def authorize(self) -> AuthorizationInfo:
        self.calls.append("authorize")
        if self.authorize_errors:
            raise self.authorize_errors.pop(0)
        self.tokens = _tokens(2_000_000_000, "new")
        # python-snoo starts its own refresh timer on every sign-in.
        self.reauth_task = self.sign_in_task = _FakeTask()
        return self.tokens


class _FakeTask:
    def __init__(self) -> None:
        self.cancelled = False

    def cancel(self) -> None:
        self.cancelled = True


class _FakeEntry:
    def __init__(self) -> None:
        self.reauths = 0

    def async_start_reauth(self, hass) -> None:  # noqa: ANN001
        self.reauths += 1


@pytest.fixture
def timers(monkeypatch) -> list[float]:  # noqa: ANN001
    """Record the delays the refresh schedules instead of arming timers."""
    delays: list[float] = []

    def fake_call_later(hass, delay, action):  # noqa: ANN001
        delays.append(delay)
        return lambda: None

    monkeypatch.setattr(cloud_auth, "async_call_later", fake_call_later)
    return delays


def _auth(cloud: _FakeCloud) -> tuple[SnooCloudAuth, _FakeEntry, list[str]]:
    entry = _FakeEntry()
    auth = SnooCloudAuth(object(), entry, cloud)
    heard: list[str] = []

    async def listener() -> None:
        heard.append(cloud.tokens.snoo)

    auth.add_listener(listener)
    return auth, entry, heard


def test_authorize_cancels_the_library_refresh(timers) -> None:  # noqa: ANN001
    cloud = _FakeCloud()
    auth, _, _ = _auth(cloud)
    asyncio.run(auth.async_authorize())
    assert cloud.reauth_task is None
    assert len(timers) == 1


def test_refresh_tells_the_listeners(timers) -> None:  # noqa: ANN001
    cloud = _FakeCloud()
    auth, _, heard = _auth(cloud)
    asyncio.run(auth.async_refresh("test"))
    assert cloud.calls == ["refresh"]
    assert heard == ["snoo-refreshed"]
    assert len(timers) == 1


def test_a_refused_refresh_signs_in_again(timers, caplog) -> None:  # noqa: ANN001
    cloud = _FakeCloud([InvalidSnooAuth("refresh token revoked")])
    auth, _, heard = _auth(cloud)
    asyncio.run(auth.async_refresh("test"))
    assert cloud.calls == ["refresh", "authorize"]
    assert heard == ["snoo-new"]
    # The sign-in's own python-snoo timer is cancelled too.
    assert cloud.sign_in_task.cancelled
    assert cloud.reauth_task is None
    assert "signing in again" in caplog.text


def test_a_failed_scheduled_refresh_retries_with_backoff(timers, caplog) -> None:  # noqa: ANN001
    errors = [OSError(101, "Network unreachable")] * (len(RETRY_DELAYS) + 1)
    cloud = _FakeCloud(list(errors))
    auth, entry, heard = _auth(cloud)
    for _ in errors:
        asyncio.run(auth._async_due(None))
    assert timers == [*RETRY_DELAYS, RETRY_DELAYS[-1]]
    assert heard == []
    assert entry.reauths == 0
    # It keeps going and recovers once the network is back.
    asyncio.run(auth._async_due(None))
    assert heard == ["snoo-refreshed"]
    assert timers[-1] > RETRY_DELAYS[-1]
    assert auth._failures == 0
    assert "retrying in 30 s" in caplog.text


def test_a_refused_password_asks_for_reauth_and_keeps_retrying(timers) -> None:  # noqa: ANN001
    cloud = _FakeCloud([InvalidSnooAuth("revoked")])
    cloud.authorize_errors = [InvalidSnooAuth("bad password")]
    auth, entry, _ = _auth(cloud)
    asyncio.run(auth._async_due(None))
    assert entry.reauths == 1
    assert timers == [RETRY_DELAYS[0]]


def test_a_failing_listener_does_not_stop_the_others(timers) -> None:  # noqa: ANN001
    cloud = _FakeCloud()
    auth, _, heard = _auth(cloud)

    async def broken() -> None:
        raise RuntimeError("boom")

    auth._listeners.insert(0, broken)
    asyncio.run(auth.async_refresh("test"))
    assert heard == ["snoo-refreshed"]


def test_concurrent_refreshes_share_one(timers) -> None:  # noqa: ANN001
    cloud = _FakeCloud()
    auth, _, _ = _auth(cloud)

    async def both() -> None:
        await asyncio.gather(auth.async_refresh("a"), auth.async_refresh("b"))

    asyncio.run(both())
    assert cloud.calls == ["refresh"]


def test_stop_prevents_further_refreshes(timers) -> None:  # noqa: ANN001
    cloud = _FakeCloud()
    auth, _, heard = _auth(cloud)
    auth.stop()
    asyncio.run(auth._async_due(None))
    assert cloud.calls == []
    assert heard == []
