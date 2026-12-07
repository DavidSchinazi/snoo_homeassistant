"""Tests for the local transport layer in the coordinator.

Two things the integration relies on and that are worth pinning down without
booting a full ``hass``:

* The bassinet's on-device ``/state`` payload parses cleanly into the very same
  :class:`python_snoo.containers.SnooData` the entity platforms read, so the
  local channel can feed them with no entity changes.
* :class:`SnooLocalCommands` maps each command the entities issue onto the
  vendored LAN client, and turns a local failure into the ``SnooCommandException``
  the entities already handle.

Both need Home Assistant and python-snoo importable; where they are not (e.g. on
the Pi, which only runs ``test_client.py``), the whole module is skipped.
"""

from __future__ import annotations

import asyncio

import pytest

containers = pytest.importorskip("python_snoo.containers")
pytest.importorskip("homeassistant")

from python_snoo.containers import SnooData, SnooLevels  # noqa: E402
from python_snoo.exceptions import SnooCommandException  # noqa: E402

from custom_components.snoo_local.coordinator import SnooLocalCommands  # noqa: E402
from custom_components.snoo_local.snoo_local import SnooLocalError  # noqa: E402


# A verbatim capture of GET /state from a real SNOO on the LAN. Note the quirks
# the device actually sends: is_active_session is the *string* "false", and
# there is an extra "prev_state"/"iot_capable" the dataclass ignores.
REAL_LOCAL_STATE = {
    "event": "status_requested",
    "event_time_ms": 1796627872370,
    "iot_capable": True,
    "left_safety_clip": 1,
    "right_safety_clip": 1,
    "rx_signal": {"rssi": -47, "strength": 95},
    "state_machine": {
        "audio": "on",
        "down_transition": "NONE",
        "hold": "off",
        "is_active_session": "false",
        "prev_state": "BASELINE",
        "session_id": "0",
        "since_session_start_ms": -1,
        "state": "ONLINE",
        "sticky_white_noise": "off",
        "time_left": -1,
        "up_transition": "NONE",
        "weaning": "off",
    },
    "sw_version": "v1.15.08",
    "system_state": "normal",
}


def test_real_local_state_parses_as_snoodata() -> None:
    """The real on-device payload yields the fields the entities read."""
    data = SnooData.from_dict(REAL_LOCAL_STATE)
    assert isinstance(data, SnooData)
    # sensor.py: state value_fn reads data.state_machine.state.name ("ONLINE"
    # -> "stop"); binary_sensor.py reads the safety clips.
    assert data.state_machine.state.name == "stop"
    assert data.left_safety_clip == 1
    assert data.right_safety_clip == 1
    # switch.py / select.py read these directly.
    assert data.state_machine.sticky_white_noise == "off"
    assert data.state_machine.hold == "off"
    # select.py reads data.state_machine.level.name; at rest it is "stop".
    assert data.state_machine.level.name == "stop"


def test_active_local_state_maps_level() -> None:
    """An in-session payload resolves to the expected select level."""
    raw = {
        **REAL_LOCAL_STATE,
        "state_machine": {
            **REAL_LOCAL_STATE["state_machine"],
            "state": "LEVEL2",
            "up_transition": "LEVEL3",  # python-snoo derives level2 from this
            "is_active_session": "true",
            "sticky_white_noise": "on",
        },
    }
    data = SnooData.from_dict(raw)
    assert data.state_machine.state.name == "level2"
    assert data.state_machine.level.name == "level2"
    assert data.state_machine.sticky_white_noise == "on"


class _FakeHass:
    """Stands in for hass: runs the executor job inline."""

    async def async_add_executor_job(self, func, *args):  # noqa: ANN001, ANN002
        return func(*args)


class _RecordingClient:
    """Records the LAN client calls the adapter makes."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []

    def start(self):
        self.calls.append(("start",))

    def set_white_noise(self, on: bool):
        self.calls.append(("set_white_noise", on))

    def send_command(self, command: str, **extra):
        self.calls.append((command, extra))


def _adapter() -> tuple[SnooLocalCommands, _RecordingClient]:
    client = _RecordingClient()
    return SnooLocalCommands(_FakeHass(), client), client


def test_adapter_start_snoo() -> None:
    adapter, client = _adapter()
    asyncio.run(adapter.start_snoo(device=None))
    assert client.calls == [("start",)]


@pytest.mark.parametrize("on", [True, False])
def test_adapter_sticky_white_noise(on: bool) -> None:
    adapter, client = _adapter()
    asyncio.run(adapter.set_sticky_white_noise(None, on))
    assert client.calls == [("set_white_noise", on)]


@pytest.mark.parametrize(
    ("hold", "expected_hold"),
    [(False, "off"), (True, "on")],
)
def test_adapter_set_level(hold: bool, expected_hold: str) -> None:
    adapter, client = _adapter()
    asyncio.run(adapter.set_level(None, SnooLevels.level2, hold=hold))
    assert client.calls == [
        ("go_to_state", {"state": "LEVEL2", "hold": expected_hold})
    ]


def test_adapter_wraps_local_error() -> None:
    """A LAN failure surfaces as the SnooCommandException entities expect."""

    class _FailingClient(_RecordingClient):
        def start(self):
            raise SnooLocalError("device unreachable")

    adapter = SnooLocalCommands(_FakeHass(), _FailingClient())
    with pytest.raises(SnooCommandException):
        asyncio.run(adapter.start_snoo(None))
