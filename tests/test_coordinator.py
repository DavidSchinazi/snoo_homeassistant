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

from custom_components.snoo_local.coordinator import (  # noqa: E402
    DEFAULT_TOKEN_REFRESH_INTERVAL,
    MIN_TOKEN_REFRESH_INTERVAL,
    SnooCloudCommands,
    SnooLocalCommands,
    parse_token_expiry,
    token_refresh_delay,
)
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

    sni = "Snoo_3286.local"
    host = "10.0.0.5"
    token = "local-secret-token-wxyz"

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


def test_adapter_logs_local_error_without_token(caplog) -> None:  # noqa: ANN001
    """A LAN failure is logged with its cause and only a token fingerprint."""

    class _FailingClient(_RecordingClient):
        def start(self):
            raise SnooLocalError("start_snoo -> 'HTTP/1.1 401 Unauthorized' ''")

    adapter = SnooLocalCommands(_FakeHass(), _FailingClient())
    with pytest.raises(SnooCommandException):
        asyncio.run(adapter.start_snoo(None))
    assert "401 Unauthorized" in caplog.text
    assert "...wxyz" in caplog.text
    assert "local-secret-token" not in caplog.text


class _FakeDevice:
    serialNumber = "3286204726327812"


class _FakeCloud:
    """Stands in for python-snoo's Snoo: records commands, can fail."""

    def __init__(self, fail: bool = False) -> None:
        self.calls: list[tuple] = []
        self.fail = fail
        self.tokens = type("T", (), {"snoo": "cloud-secret-token-abcd"})()

    async def _do(self, *call):  # noqa: ANN002
        self.calls.append(call)
        if self.fail:
            try:
                raise TimeoutError("mqtt publish timed out")
            except TimeoutError as err:
                raise SnooCommandException from err

    def start_snoo(self, device):  # noqa: ANN001
        return self._do("start_snoo", device)

    def set_sticky_white_noise(self, device, on):  # noqa: ANN001
        return self._do("set_sticky_white_noise", device, on)

    def set_level(self, device, level, hold=False):  # noqa: ANN001
        return self._do("set_level", device, level, hold)


def test_cloud_commands_pass_through() -> None:
    cloud = _FakeCloud()
    commands = SnooCloudCommands(cloud)
    device = _FakeDevice()
    asyncio.run(commands.start_snoo(device))
    asyncio.run(commands.set_sticky_white_noise(device, True))
    asyncio.run(commands.set_level(device, SnooLevels.level2, hold=True))
    assert cloud.calls == [
        ("start_snoo", device),
        ("set_sticky_white_noise", device, True),
        ("set_level", device, SnooLevels.level2, True),
    ]


def test_cloud_commands_log_cause_and_reraise(caplog) -> None:  # noqa: ANN001
    commands = SnooCloudCommands(_FakeCloud(fail=True))
    with pytest.raises(SnooCommandException):
        asyncio.run(commands.start_snoo(_FakeDevice()))
    assert "mqtt publish timed out" in caplog.text
    assert "...abcd" in caplog.text
    assert "cloud-secret-token" not in caplog.text


class _FlakyClient(_RecordingClient):
    """Fails ``start`` until its token equals ``good_token``."""

    def __init__(self, good_token: str) -> None:
        super().__init__()
        self.good_token = good_token

    def start(self):
        self.calls.append(("start", self.token))
        if self.token != self.good_token:
            raise SnooLocalError("start_snoo -> 'HTTP/1.1 401 Unauthorized' ''")


def _refetcher(client: _RecordingClient, new_token: str):  # noqa: ANN202
    async def refetch() -> None:
        client.token = new_token

    return refetch


def test_retry_with_new_token_succeeds(caplog) -> None:  # noqa: ANN001
    client = _FlakyClient(good_token="fresh-secret-token-9999")
    adapter = SnooLocalCommands(
        _FakeHass(), client, _refetcher(client, "fresh-secret-token-9999")
    )
    asyncio.run(adapter.start_snoo(None))
    assert client.calls == [
        ("start", "local-secret-token-wxyz"),
        ("start", "fresh-secret-token-9999"),
    ]
    assert "old ...wxyz" in caplog.text
    assert "new ...9999" in caplog.text
    assert "retry succeeded (token changed" in caplog.text
    assert "secret-token" not in caplog.text


def test_retry_with_same_token_is_flagged_unchanged(caplog) -> None:  # noqa: ANN001
    class _OnceFailing(_RecordingClient):
        def start(self):
            self.calls.append(("start",))
            if len(self.calls) == 1:
                raise OSError("connection reset")

    client = _OnceFailing()
    adapter = SnooLocalCommands(_FakeHass(), client, _refetcher(client, client.token))
    asyncio.run(adapter.start_snoo(None))
    assert len(client.calls) == 2
    assert "retry succeeded (token UNCHANGED" in caplog.text


def test_retry_failure_raises(caplog) -> None:  # noqa: ANN001
    client = _FlakyClient(good_token="never")
    adapter = SnooLocalCommands(_FakeHass(), client, _refetcher(client, "other-tok-1"))
    with pytest.raises(SnooCommandException):
        asyncio.run(adapter.start_snoo(None))
    assert "retry failed too (token changed)" in caplog.text


def test_refetch_failure_keeps_original_error(caplog) -> None:  # noqa: ANN001
    client = _FlakyClient(good_token="never")

    async def broken() -> None:
        raise RuntimeError("cloud down")

    adapter = SnooLocalCommands(_FakeHass(), client, broken)
    with pytest.raises(SnooCommandException, match="401"):
        asyncio.run(adapter.start_snoo(None))
    assert len(client.calls) == 1
    assert "could not re-fetch the local token" in caplog.text
    assert "cloud down" in caplog.text


def test_failure_log_names_partial_command(caplog) -> None:  # noqa: ANN001
    class _Failing(_RecordingClient):
        def send_command(self, command: str, **extra):
            raise SnooLocalError("nope")

    adapter = SnooLocalCommands(_FakeHass(), _Failing())
    with pytest.raises(SnooCommandException):
        asyncio.run(adapter.set_level(None, SnooLevels.level2))
    assert "send_command('go_to_state', state='LEVEL2', hold='off')" in caplog.text


NOW = 1796690000.0  # 2026-12-08T02:33:20Z
REAL_EXPIRY = "1796774400"  # 2026-12-09T00:00:00Z, as the cloud sent it


def test_refresh_after_half_the_remaining_validity() -> None:
    # ~23.4 h left -> refresh in ~11.7 h.
    assert token_refresh_delay(REAL_EXPIRY, NOW) == (1796774400 - NOW) / 2


def test_refresh_never_more_than_hourly() -> None:
    # 90 min left would give 45 min; clamped up to an hour.
    assert token_refresh_delay(str(int(NOW + 5400)), NOW) == MIN_TOKEN_REFRESH_INTERVAL
    # Already expired.
    assert token_refresh_delay(str(int(NOW - 60)), NOW) == MIN_TOKEN_REFRESH_INTERVAL


@pytest.mark.parametrize("expiry", ["", None, "soon", "0", "-5"])
def test_refresh_without_usable_expiry_uses_default(expiry) -> None:  # noqa: ANN001
    assert token_refresh_delay(expiry, NOW) == DEFAULT_TOKEN_REFRESH_INTERVAL


def test_expiry_in_milliseconds_is_scaled() -> None:
    assert parse_token_expiry("1796774400000") == 1796774400.0
    assert parse_token_expiry(1796774400) == 1796774400.0
