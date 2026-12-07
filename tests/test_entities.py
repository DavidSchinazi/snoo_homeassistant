"""Tests for the entities' computed properties (requires Home Assistant).

These don't boot a full ``hass``; they construct each entity without running
``__init__`` and drive its properties from sample coordinator data, so they
verify the state-mapping logic against the real HA entity base classes.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from custom_components.snoo_local.entity import as_bool
from custom_components.snoo_local.select import SnooLevelSelect
from custom_components.snoo_local.sensor import SnooSignalSensor, SnooStatusSensor
from custom_components.snoo_local.switch import SnooSessionSwitch, SnooWhiteNoiseSwitch


def _entity(cls: type, data: dict[str, Any]):
    """Build an entity instance with a stub coordinator, bypassing __init__."""
    inst = object.__new__(cls)
    inst.coordinator = SimpleNamespace(data=data, device=SimpleNamespace())
    return inst


@pytest.mark.parametrize(
    ("value", "expected"),
    [(True, True), (False, False), ("on", True), ("off", False), ("true", True), (None, False)],
)
def test_as_bool(value: Any, expected: bool) -> None:
    assert as_bool(value) is expected


def test_status_sensor() -> None:
    e = _entity(SnooStatusSensor, {"state_machine": {"state": "BASELINE"}})
    assert e.native_value == "BASELINE"


def test_signal_sensor() -> None:
    assert _entity(SnooSignalSensor, {"rx_signal": {"rssi": -56}}).native_value == -56
    assert _entity(SnooSignalSensor, {}).native_value is None


@pytest.mark.parametrize(("active", "expected"), [(True, True), (False, False), ("on", True)])
def test_session_switch(active: Any, expected: bool) -> None:
    e = _entity(SnooSessionSwitch, {"state_machine": {"is_active_session": active}})
    assert e.is_on is expected


@pytest.mark.parametrize(("value", "expected"), [("on", True), ("off", False)])
def test_white_noise_switch(value: str, expected: bool) -> None:
    e = _entity(SnooWhiteNoiseSwitch, {"state_machine": {"sticky_white_noise": value}})
    assert e.is_on is expected


@pytest.mark.parametrize(
    ("state", "option"),
    [("BASELINE", "baseline"), ("LEVEL1", "level1"), ("LEVEL4", "level4"),
     ("ONLINE", None), ("", None)],
)
def test_level_select_current_option(state: str, option: str | None) -> None:
    e = _entity(SnooLevelSelect, {"state_machine": {"state": state}})
    assert e.current_option == option
