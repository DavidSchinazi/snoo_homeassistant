"""Tests for reading and saving the baby settings in the cloud."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

pytest.importorskip("python_snoo")
pytest.importorskip("homeassistant")

import aiohttp  # noqa: E402

from custom_components.snoo_local.baby_settings import (  # noqa: E402
    SnooBabySettings,
    SnooSettingsError,
)

SETTINGS = {
    "responsivenessLevel": "lvl0",
    "minimalLevelVolume": "lvl-2",
    "soothingLevelVolume": "lvl0",
    "motionLimiter": False,
}


class FakeResponse:
    def __init__(self, status: int, body: object) -> None:
        self.status = status
        self._text = body if isinstance(body, str) else json.dumps(body)

    async def text(self) -> str:
        return self._text

    async def __aenter__(self) -> FakeResponse:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None


class FakeSession:
    """Answers each request with the next queued reply and records it."""

    def __init__(self, *replies: object) -> None:
        self.replies = list(replies)
        self.calls: list[tuple[str, str, object, str]] = []

    def request(self, method, url, json=None, headers=None, timeout=None):  # noqa: ANN001
        self.calls.append((method, url, json, headers["authorization"]))
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


def _snoo(session: FakeSession, token: str = "id-1") -> SimpleNamespace:
    snoo = SimpleNamespace(session=session, tokens=SimpleNamespace(aws_id=token))
    snoo.generate_snoo_auth_headers = lambda t: {"authorization": f"Bearer {t}"}
    return snoo


def _record(**changes: object) -> dict:
    return {"_id": "baby", "settings": {**SETTINGS, **changes}}


def test_get_returns_the_settings() -> None:
    session = FakeSession(FakeResponse(200, _record()))
    api = SnooBabySettings(_snoo(session), "baby")
    assert asyncio.run(api.async_get()) == SETTINGS
    method, url, body, _ = session.calls[0]
    assert method == "GET"
    assert url.endswith("/us/me/v10/babies/baby")
    assert body is None


def test_set_patches_only_the_change() -> None:
    session = FakeSession(FakeResponse(200, _record(minimalLevelVolume="lvl+2")))
    api = SnooBabySettings(_snoo(session), "baby")
    settings = asyncio.run(api.async_set({"minimalLevelVolume": "lvl+2"}))
    assert settings["minimalLevelVolume"] == "lvl+2"
    assert session.calls[0][0] == "PATCH"
    assert session.calls[0][2] == {"settings": {"minimalLevelVolume": "lvl+2"}}


def test_set_raises_when_the_cloud_silently_keeps_the_old_value() -> None:
    # What the cloud does for a subscription-only setting.
    session = FakeSession(FakeResponse(200, _record()))
    api = SnooBabySettings(_snoo(session), "baby")
    with pytest.raises(SnooSettingsError, match="did not save"):
        asyncio.run(api.async_set({"responsivenessLevel": "lvl+1"}))


def test_validation_error_is_raised() -> None:
    body = {"error": {"status": 400, "message": "must be one of [...]"}}
    session = FakeSession(FakeResponse(400, body))
    api = SnooBabySettings(_snoo(session), "baby")
    with pytest.raises(SnooSettingsError, match="400"):
        asyncio.run(api.async_set({"minimalLevelVolume": "loud"}))


def test_401_refreshes_the_token_and_retries_once() -> None:
    session = FakeSession(FakeResponse(401, "expired"), FakeResponse(200, _record()))
    snoo = _snoo(session, token="old")
    reasons: list[str] = []

    async def refresh(reason: str) -> None:
        reasons.append(reason)
        snoo.tokens = SimpleNamespace(aws_id="new")

    api = SnooBabySettings(snoo, "baby", refresh)
    assert asyncio.run(api.async_get()) == SETTINGS
    assert [call[3] for call in session.calls] == ["Bearer old", "Bearer new"]
    assert len(reasons) == 1


def test_a_second_401_is_an_error() -> None:
    session = FakeSession(FakeResponse(401, "no"), FakeResponse(401, "no"))

    async def refresh(reason: str) -> None:
        return None

    api = SnooBabySettings(_snoo(session), "baby", refresh)
    with pytest.raises(SnooSettingsError, match="401"):
        asyncio.run(api.async_get())
    assert len(session.calls) == 2


def test_a_failed_refresh_is_an_error() -> None:
    session = FakeSession(FakeResponse(401, "no"))

    async def refresh(reason: str) -> None:
        raise RuntimeError("cognito down")

    api = SnooBabySettings(_snoo(session), "baby", refresh)
    with pytest.raises(SnooSettingsError, match="token refresh failed"):
        asyncio.run(api.async_get())


@pytest.mark.parametrize(
    "reply",
    [
        aiohttp.ClientConnectionError("down"),
        TimeoutError(),
        FakeResponse(200, "not json"),
        FakeResponse(200, {"_id": "baby"}),
    ],
)
def test_transport_and_shape_errors_are_settings_errors(reply) -> None:  # noqa: ANN001
    api = SnooBabySettings(_snoo(FakeSession(reply)), "baby")
    with pytest.raises(SnooSettingsError):
        asyncio.run(api.async_get())


def test_not_signed_in_is_an_error() -> None:
    snoo = _snoo(FakeSession())
    snoo.tokens = None
    with pytest.raises(SnooSettingsError, match="not signed in"):
        asyncio.run(SnooBabySettings(snoo, "baby").async_get())


def test_select_options_match_cloud_values_and_translations() -> None:
    import pathlib

    from custom_components.snoo_local.baby_settings import (
        MINIMAL_LEVEL_VOLUMES,
        SOOTHING_LEVEL_VOLUMES,
    )
    from custom_components.snoo_local.select import SETTING_SELECT_DESCRIPTIONS
    from custom_components.snoo_local.switch import SETTING_SWITCH_DESCRIPTIONS

    allowed = {
        "minimalLevelVolume": MINIMAL_LEVEL_VOLUMES,
        "soothingLevelVolume": SOOTHING_LEVEL_VOLUMES,
    }
    root = pathlib.Path(__file__).parent.parent / "custom_components" / "snoo_local"
    en = json.loads((root / "translations" / "en.json").read_text())["entity"]
    strings = json.loads((root / "strings.json").read_text())["entity"]
    for desc in SETTING_SELECT_DESCRIPTIONS:
        assert list(desc.values) == desc.options
        assert sorted(desc.values.values()) == sorted(allowed[desc.setting])
        for table in (en, strings):
            assert set(table["select"][desc.translation_key]["state"]) == set(desc.options)
    for desc in SETTING_SWITCH_DESCRIPTIONS:
        assert desc.translation_key in en["switch"]
        assert desc.translation_key in strings["switch"]
