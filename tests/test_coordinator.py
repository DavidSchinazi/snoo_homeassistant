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
from custom_components.snoo_local.snoo_local import (  # noqa: E402
    SnooLocalError,
    SnooLocalNoStateError,
)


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


# -- Switching channels at runtime ------------------------------------------

import threading  # noqa: E402

from custom_components.snoo_local import coordinator as coord_mod  # noqa: E402
from custom_components.snoo_local.coordinator import (  # noqa: E402
    LAN_FAILURES_BEFORE_CLOUD,
    SnooCoordinator,
)


class _InlineLoop:
    """Runs call_soon_threadsafe callbacks immediately, on the calling thread."""

    def call_soon_threadsafe(self, func, *args):  # noqa: ANN001, ANN002
        func(*args)


class _ScriptedClient:
    """A LAN client whose successive stream_state calls follow a script.

    Each entry is an exception to raise on connect, or a list of state dicts
    to yield before the stream ends.
    """

    host = "10.0.0.5"
    token = "local-secret-token-wxyz"

    def __init__(self, script: list) -> None:
        self.script = list(script)
        self.state = REAL_LOCAL_STATE

    def stream_state(self, should_stop=None):  # noqa: ANN001
        step = self.script.pop(0)
        if isinstance(step, BaseException):
            raise step
        yield from step

    def get_state(self):
        if isinstance(self.state, BaseException):
            raise self.state
        return self.state


class _FakeTask:
    def __init__(self) -> None:
        self.cancelled = False

    def cancel(self) -> None:
        self.cancelled = True


def _bare_coordinator(client: _ScriptedClient) -> SnooCoordinator:
    """A coordinator with just what the switching logic touches (no hass)."""
    coordinator = SnooCoordinator.__new__(SnooCoordinator)
    coordinator.hass = type(
        "H",
        (),
        {"loop": _InlineLoop(), "async_add_executor_job": _FakeHass.async_add_executor_job},
    )()
    coordinator.instance_name = "Snoo_3286"
    coordinator.device = _FakeDevice()
    coordinator.device_unique_id = _FakeDevice.serialNumber
    coordinator._local_client = client
    coordinator._stop = threading.Event()
    coordinator._stream_restart = threading.Event()
    coordinator._thread = None
    coordinator._lan_probe_unsub = None
    coordinator._health_unsub = None
    coordinator._cloud_status_unsub = None
    coordinator._token_refresh_unsub = None
    coordinator._last_cloud_message = 0.0
    coordinator._last_status_request = 0.0
    coordinator._cloud_restarting = False
    coordinator._auth = None
    coordinator.updates = []
    coordinator.errors = []
    coordinator.switches = []
    coordinator.async_set_updated_data = coordinator.updates.append
    coordinator.async_set_update_error = coordinator.errors.append
    coordinator.last_update_success = True
    coordinator._unhealthy_since = None
    coordinator._unhealthy_reason = ""
    coordinator._unavailable_unsub = None
    # Problems are recorded as errors; the grace-period logic is tested apart.
    coordinator._mark_unhealthy = coordinator.errors.append
    coordinator._request_cloud_switch = lambda n, err: coordinator.switches.append(
        (n, err)
    )
    coordinator._resolve_host_blocking = lambda: None
    coordinator.refetches = 0
    coordinator._refetch_token_from_thread = _refetch_script(coordinator, [])
    return coordinator


def _refetch_script(coordinator: SnooCoordinator, changed: list[bool]):  # noqa: ANN202
    """A stand-in for the reader thread's token re-fetch.

    Each call pops whether the token changed (False once the list is empty).
    """

    def refetch() -> bool:
        coordinator.refetches += 1
        return changed.pop(0) if changed else False

    return refetch


@pytest.fixture(autouse=True)
def _no_reconnect_delay(monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.setattr(coord_mod, "RECONNECT_DELAY", 0)


def test_reader_switches_to_cloud_after_repeated_failures() -> None:
    refused = ConnectionRefusedError(111, "Connection refused")
    client = _ScriptedClient([refused] * LAN_FAILURES_BEFORE_CLOUD)
    coordinator = _bare_coordinator(client)
    coordinator._run_stream()  # returns by itself once it gives up
    assert coordinator.switches == [(LAN_FAILURES_BEFORE_CLOUD, refused)]
    assert len(coordinator.errors) == LAN_FAILURES_BEFORE_CLOUD
    assert client.script == []


def test_a_stream_with_events_resets_the_failure_count() -> None:
    err = SnooLocalError("TLS handshake failed")
    n = LAN_FAILURES_BEFORE_CLOUD
    # n-1 failures, a working stream that later drops, then n more failures.
    client = _ScriptedClient(
        [err] * (n - 1) + [[REAL_LOCAL_STATE, REAL_LOCAL_STATE]] + [err] * n
    )
    coordinator = _bare_coordinator(client)
    coordinator._run_stream()
    assert coordinator.switches == [(n, err)]
    assert len(coordinator.updates) == 2
    assert client.script == []


def test_a_stream_that_ends_without_state_counts_as_failed() -> None:
    # E.g. the device answers but rejects the token: no data events.
    client = _ScriptedClient([[]] * LAN_FAILURES_BEFORE_CLOUD)
    coordinator = _bare_coordinator(client)
    coordinator._run_stream()
    assert coordinator.switches == [(LAN_FAILURES_BEFORE_CLOUD, None)]


def test_a_new_token_gets_one_more_lan_attempt() -> None:
    n = LAN_FAILURES_BEFORE_CLOUD
    err = SnooLocalError("no state")
    # n failures; the re-fetched token works; later, n failures with an
    # unchanged token.
    client = _ScriptedClient([err] * n + [[REAL_LOCAL_STATE]] + [err] * n)
    coordinator = _bare_coordinator(client)
    coordinator._refetch_token_from_thread = _refetch_script(coordinator, [True])
    coordinator._run_stream()
    assert coordinator.refetches == 2  # once per run of failures
    assert len(coordinator.updates) == 1
    assert coordinator.switches == [(n, err)]
    assert client.script == []


def test_an_unchanged_token_switches_at_once() -> None:
    n = LAN_FAILURES_BEFORE_CLOUD
    client = _ScriptedClient([OSError("down")] * n)
    coordinator = _bare_coordinator(client)
    coordinator._run_stream()
    assert coordinator.refetches == 1
    assert len(coordinator.switches) == 1


def test_a_new_token_that_fails_too_switches() -> None:
    n = LAN_FAILURES_BEFORE_CLOUD
    err = SnooLocalError("no state")
    client = _ScriptedClient([err] * (n + 1))
    coordinator = _bare_coordinator(client)
    coordinator._refetch_token_from_thread = _refetch_script(
        coordinator, [True, True]
    )
    coordinator._run_stream()
    assert coordinator.refetches == 1
    assert coordinator.switches == [(n, err)]
    assert client.script == []


def test_reader_stopped_for_unload_does_not_switch() -> None:
    client = _ScriptedClient([OSError("down")] * 10)
    coordinator = _bare_coordinator(client)
    coordinator._stop.set()
    coordinator._run_stream()
    assert coordinator.switches == []


def _recording(coordinator: SnooCoordinator) -> list[str]:
    calls: list[str] = []

    async def setup_cloud() -> None:
        calls.append("setup_cloud")

    async def resolve() -> None:
        calls.append("resolve")

    coordinator._setup_cloud = setup_cloud
    coordinator._async_resolve_host = resolve
    coordinator._schedule_lan_probe = lambda: calls.append("schedule_probe")
    coordinator._start_local = lambda: calls.append("start_local")
    return calls


def test_switch_to_cloud_sets_up_cloud_and_probes(caplog) -> None:  # noqa: ANN001
    coordinator = _bare_coordinator(_ScriptedClient([]))
    calls = _recording(coordinator)
    err = ConnectionRefusedError(111, "Connection refused")
    asyncio.run(coordinator._async_switch_to_cloud(3, err))
    assert calls == ["setup_cloud", "schedule_probe"]
    assert "lost the LAN channel (3 reconnects failed" in caplog.text
    assert "switching to the cloud channel" in caplog.text


def test_switch_to_cloud_still_probes_if_cloud_fails(caplog) -> None:  # noqa: ANN001
    coordinator = _bare_coordinator(_ScriptedClient([]))
    calls = _recording(coordinator)

    async def broken() -> None:
        raise TimeoutError("mqtt")

    coordinator._setup_cloud = broken
    asyncio.run(coordinator._async_switch_to_cloud(3, None))
    assert calls == ["schedule_probe"]
    assert "cloud channel setup failed too" in caplog.text


def test_switch_to_cloud_after_unload_does_nothing() -> None:
    coordinator = _bare_coordinator(_ScriptedClient([]))
    calls = _recording(coordinator)
    coordinator._stop.set()
    asyncio.run(coordinator._async_switch_to_cloud(3, None))
    assert calls == []


def _on_cloud(coordinator: SnooCoordinator) -> _FakeTask:
    task = _FakeTask()
    cloud = _FakeCloud()
    cloud._mqtt_tasks = {_FakeDevice.serialNumber: task}
    cloud._mqtt_callbacks = {_FakeDevice.serialNumber: ("device", "callback")}
    coordinator.cloud = cloud
    return task


def test_probe_switches_back_to_lan(caplog) -> None:  # noqa: ANN001
    coordinator = _bare_coordinator(_ScriptedClient([]))
    calls = _recording(coordinator)
    task = _on_cloud(coordinator)
    asyncio.run(coordinator._async_lan_probe_due(None))
    assert calls == ["resolve", "start_local"]
    # The cloud subscription is gone and python-snoo will not resubscribe it.
    assert task.cancelled
    assert coordinator.cloud._mqtt_tasks == {}
    assert coordinator.cloud._mqtt_callbacks == {}
    assert len(coordinator.updates) == 1
    assert "reachable on the LAN again" in caplog.text


def test_probe_failure_stays_on_cloud() -> None:
    client = _ScriptedClient([])
    client.state = OSError("No route to host")
    coordinator = _bare_coordinator(client)
    calls = _recording(coordinator)
    task = _on_cloud(coordinator)
    asyncio.run(coordinator._async_lan_probe_due(None))
    assert calls == ["resolve", "schedule_probe"]
    assert not task.cancelled
    assert coordinator.updates == []


def _probe_refetch(coordinator: SnooCoordinator, client, new_token: str | None):  # noqa: ANN001
    """Make the coordinator's token re-fetch hand out ``new_token``."""
    calls: list[str] = []

    async def refetch() -> None:
        calls.append("refetch")
        if new_token is not None:
            client.token = new_token
            client.state = REAL_LOCAL_STATE

    coordinator._async_refetch_local_token = refetch
    return calls


def test_probe_retries_with_a_new_token() -> None:
    client = _ScriptedClient([])
    client.state = SnooLocalNoStateError("No state received from device")
    coordinator = _bare_coordinator(client)
    calls = _recording(coordinator)
    refetches = _probe_refetch(coordinator, client, "new-token-0000")
    task = _on_cloud(coordinator)
    asyncio.run(coordinator._async_lan_probe_due(None))
    assert refetches == ["refetch"]
    assert calls == ["resolve", "start_local"]
    assert task.cancelled
    assert len(coordinator.updates) == 1


def test_probe_with_an_unchanged_token_stays_on_cloud() -> None:
    client = _ScriptedClient([])
    client.state = SnooLocalNoStateError("No state received from device")
    coordinator = _bare_coordinator(client)
    calls = _recording(coordinator)
    refetches = _probe_refetch(coordinator, client, None)
    task = _on_cloud(coordinator)
    asyncio.run(coordinator._async_lan_probe_due(None))
    assert refetches == ["refetch"]
    assert calls == ["resolve", "schedule_probe"]
    assert not task.cancelled


def test_probe_of_an_unreachable_device_does_not_refetch() -> None:
    client = _ScriptedClient([])
    client.state = OSError("No route to host")
    coordinator = _bare_coordinator(client)
    _recording(coordinator)
    refetches = _probe_refetch(coordinator, client, "new-token-0000")
    _on_cloud(coordinator)
    asyncio.run(coordinator._async_lan_probe_due(None))
    assert refetches == []


# -- The channel a device lands on is always logged at WARNING ---------------

import logging  # noqa: E402


def _warnings(caplog) -> list[str]:  # noqa: ANN001
    return [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]


def test_setup_on_the_lan_logs_at_warning(caplog) -> None:  # noqa: ANN001
    coordinator = _bare_coordinator(_ScriptedClient([]))
    calls = _recording(coordinator)

    async def setup_local() -> None:
        calls.append("setup_local")

    coordinator._setup_local = setup_local
    coordinator._schedule_token_refresh = lambda: None
    asyncio.run(coordinator.setup())
    assert calls == ["setup_local"]
    assert _warnings(caplog) == ["SNOO Snoo_3286 connected over the LAN (local channel)"]


def test_setup_without_local_credentials_logs_at_warning(caplog) -> None:  # noqa: ANN001
    coordinator = _bare_coordinator(_ScriptedClient([]))
    coordinator._local_client = None
    calls = _recording(coordinator)
    asyncio.run(coordinator.setup())
    assert calls == ["setup_cloud"]
    assert _warnings(caplog) == [
        "SNOO Snoo_3286 has no local credentials from the cloud; using the "
        "cloud channel"
    ]


def test_setup_fallback_logs_at_warning(caplog) -> None:  # noqa: ANN001
    coordinator = _bare_coordinator(_ScriptedClient([]))
    calls = _recording(coordinator)

    async def setup_local() -> None:
        raise SnooLocalError("Could not find Snoo_3286 on the network via mDNS")

    coordinator._setup_local = setup_local
    coordinator._schedule_token_refresh = lambda: None
    asyncio.run(coordinator.setup())
    assert calls == ["setup_cloud", "schedule_probe"]
    assert len(_warnings(caplog)) == 1
    assert "falling back to the cloud channel" in _warnings(caplog)[0]


# -- The reader thread's token re-fetch runs on the event loop ---------------


def _with_real_loop(coordinator: SnooCoordinator, refetch) -> asyncio.AbstractEventLoop:  # noqa: ANN001
    loop = asyncio.new_event_loop()
    threading.Thread(target=loop.run_forever, daemon=True).start()
    coordinator.hass.loop = loop
    coordinator._async_refetch_local_token = refetch
    del coordinator._refetch_token_from_thread  # the real method
    return loop


def _close_loop(loop: asyncio.AbstractEventLoop) -> None:
    """Stop the background loop and close it (an unclosed one errors at GC)."""
    loop.call_soon_threadsafe(loop.stop)
    while loop.is_running():
        pass
    loop.close()


def test_thread_refetch_reports_a_changed_token() -> None:
    client = _ScriptedClient([])
    coordinator = _bare_coordinator(client)

    async def refetch() -> None:
        client.token = "new-token-0000"

    loop = _with_real_loop(coordinator, refetch)
    try:
        assert coordinator._refetch_token_from_thread() is True
        assert coordinator._refetch_token_from_thread() is False  # unchanged now
    finally:
        _close_loop(loop)


def test_thread_refetch_failure_counts_as_unchanged() -> None:
    coordinator = _bare_coordinator(_ScriptedClient([]))

    async def refetch() -> None:
        raise SnooLocalError("cloud down")

    loop = _with_real_loop(coordinator, refetch)
    try:
        assert coordinator._refetch_token_from_thread() is False
    finally:
        _close_loop(loop)


# -- Health checks ------------------------------------------------------------

import copy  # noqa: E402

from custom_components.snoo_local.coordinator import (  # noqa: E402
    CLOUD_STATUS_INTERVAL,
    state_summary,
)
from custom_components.snoo_local.snoo_local import SnooAuthError  # noqa: E402


def _state(**machine) -> dict:  # noqa: ANN003
    raw = copy.deepcopy(REAL_LOCAL_STATE)
    raw["state_machine"].update(machine)
    return raw


def test_summary_ignores_countdowns_and_the_event() -> None:
    a = SnooData.from_dict(_state(time_left=120, since_session_start_ms=5))
    b_raw = _state(time_left=60, since_session_start_ms=65000)
    b_raw.update(event="timer", event_time_ms=1, rx_signal={"rssi": -80, "strength": 20})
    assert state_summary(a) == state_summary(SnooData.from_dict(b_raw))


def test_summary_sees_a_new_state_and_a_clip() -> None:
    base = SnooData.from_dict(REAL_LOCAL_STATE)
    assert state_summary(base) != state_summary(
        SnooData.from_dict(_state(state="LEVEL2", up_transition="LEVEL3"))
    )
    clipped = copy.deepcopy(REAL_LOCAL_STATE)
    clipped["left_safety_clip"] = 0
    assert state_summary(base) != state_summary(SnooData.from_dict(clipped))


@pytest.fixture
def no_catchup(monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.setattr(coord_mod, "STREAM_CATCHUP_DELAY", 0)


def _lan(client: _ScriptedClient, data: dict | None) -> SnooCoordinator:
    coordinator = _bare_coordinator(client)
    coordinator.snoo = SnooLocalCommands(_FakeHass(), client)
    coordinator.data = SnooData.from_dict(data) if data is not None else None

    def set_data(new) -> None:  # noqa: ANN001
        coordinator.updates.append(new)
        coordinator.data = new

    coordinator.async_set_updated_data = set_data
    return coordinator


def test_lan_poll_matching_the_stream_does_nothing(no_catchup) -> None:  # noqa: ANN001
    client = _ScriptedClient([])
    client.state = _state(time_left=30)  # only a countdown moved
    coordinator = _lan(client, REAL_LOCAL_STATE)
    asyncio.run(coordinator._async_check_lan())
    assert coordinator.updates == []
    assert not coordinator._stream_restart.is_set()


def test_lan_poll_that_finds_a_missed_update_restarts_the_stream(no_catchup, caplog) -> None:  # noqa: ANN001
    client = _ScriptedClient([])
    client.state = _state(state="LEVEL1", up_transition="LEVEL2", down_transition="BASELINE")
    coordinator = _lan(client, REAL_LOCAL_STATE)
    asyncio.run(coordinator._async_check_lan())
    assert [u.state_machine.state.name for u in coordinator.updates] == ["level1"]
    assert coordinator._stream_restart.is_set()
    assert "stream missed an update (stream has stop, device reports level1)" in caplog.text


def test_lan_poll_gives_a_live_stream_time_to_catch_up(monkeypatch) -> None:  # noqa: ANN001
    client = _ScriptedClient([])
    client.state = _state(state="LEVEL1", up_transition="LEVEL2", down_transition="BASELINE")
    coordinator = _lan(client, REAL_LOCAL_STATE)
    streamed = SnooData.from_dict(client.state)

    async def stream_delivers(_delay) -> None:  # noqa: ANN001
        coordinator.data = streamed  # the stream's own event lands meanwhile

    monkeypatch.setattr(coord_mod.asyncio, "sleep", stream_delivers)
    asyncio.run(coordinator._async_check_lan())
    assert coordinator.updates == []
    assert not coordinator._stream_restart.is_set()


def test_lan_poll_failure_restarts_the_stream(caplog) -> None:  # noqa: ANN001
    client = _ScriptedClient([])
    client.state = TimeoutError("timed out")
    coordinator = _lan(client, REAL_LOCAL_STATE)
    asyncio.run(coordinator._async_check_lan())
    assert coordinator._stream_restart.is_set()
    assert "LAN state poll failed (TimeoutError: timed out)" in caplog.text


class _StoppableClient(_ScriptedClient):
    """Streams one state, then idles until told to stop."""

    def stream_state(self, should_stop=None):  # noqa: ANN001
        step = self.script.pop(0)
        if isinstance(step, BaseException):
            raise step
        yield from step
        while not should_stop():
            pass


def test_a_restart_request_reconnects_the_stream() -> None:
    client = _StoppableClient([[REAL_LOCAL_STATE], [REAL_LOCAL_STATE]])
    coordinator = _bare_coordinator(client)
    thread = threading.Thread(target=coordinator._run_stream, daemon=True)
    thread.start()
    while len(coordinator.updates) < 1:
        pass
    coordinator._stream_restart.set()
    while len(coordinator.updates) < 2:
        pass
    coordinator._stop.set()
    thread.join(5)
    assert not thread.is_alive()
    assert client.script == []
    assert coordinator.switches == []


class _HealthCloud(_FakeCloud):
    """A cloud client with python-snoo's subscription bookkeeping."""

    def __init__(self) -> None:
        super().__init__()
        self._mqtt_tasks: dict = {}
        self._mqtt_callbacks: dict = {}
        self.subscribes = 0
        self.status_requests = 0
        self.status_error: BaseException | None = None

    def start_subscribe(self, device, function) -> None:  # noqa: ANN001
        self.subscribes += 1
        self._mqtt_callbacks[device.serialNumber] = (device, function)
        self._mqtt_tasks[device.serialNumber] = asyncio.get_running_loop().create_future()

    async def get_status(self, device) -> None:  # noqa: ANN001
        self.status_requests += 1
        if self.status_error is not None:
            raise SnooCommandException from self.status_error


def _cloud(monkeypatch) -> tuple[SnooCoordinator, _HealthCloud, list]:  # noqa: ANN001
    coordinator = _bare_coordinator(_ScriptedClient([]))
    cloud = _HealthCloud()
    coordinator.cloud = cloud
    coordinator.snoo = SnooCloudCommands(cloud)
    timers: list = []

    def fake_call_later(hass, delay, action):  # noqa: ANN001
        timers.append((delay, action))
        return lambda: None

    monkeypatch.setattr(coord_mod, "async_call_later", fake_call_later)
    return coordinator, cloud, timers


def test_a_closed_mqtt_connection_is_reopened(monkeypatch, caplog) -> None:  # noqa: ANN001
    coordinator, cloud, _ = _cloud(monkeypatch)
    asyncio.run(coordinator._async_check_cloud())  # no task at all
    assert cloud.subscribes == 1
    assert cloud.status_requests == 1
    assert "reconnecting the cloud channel: the MQTT connection closed" in caplog.text


def test_no_status_request_before_the_interval(monkeypatch) -> None:  # noqa: ANN001
    coordinator, cloud, timers = _cloud(monkeypatch)

    async def run() -> None:
        cloud.start_subscribe(coordinator.device, None)
        coordinator._last_status_request = coord_mod.time.monotonic()
        await coordinator._async_check_cloud()

    asyncio.run(run())
    assert cloud.status_requests == 0
    assert timers == []


def _due_check(coordinator, cloud, answer: bool) -> None:  # noqa: ANN001
    async def run() -> None:
        cloud.start_subscribe(coordinator.device, None)
        coordinator._last_status_request = (
            coord_mod.time.monotonic() - CLOUD_STATUS_INTERVAL - 1
        )
        await coordinator._async_check_cloud()
        if answer:
            coordinator._on_cloud_data(SnooData.from_dict(REAL_LOCAL_STATE))
        _, action = coordinator.timers[-1]
        await action(None)

    asyncio.run(run())


def test_a_status_request_with_an_answer_keeps_the_connection(monkeypatch) -> None:  # noqa: ANN001
    coordinator, cloud, timers = _cloud(monkeypatch)
    coordinator.timers = timers
    _due_check(coordinator, cloud, answer=True)
    assert cloud.status_requests == 1
    assert cloud.subscribes == 1  # the one made by the test
    assert len(coordinator.updates) == 1


def test_a_status_request_without_an_answer_reconnects(monkeypatch, caplog) -> None:  # noqa: ANN001
    coordinator, cloud, timers = _cloud(monkeypatch)
    coordinator.timers = timers
    _due_check(coordinator, cloud, answer=False)
    assert cloud.subscribes == 2
    assert cloud.status_requests == 1  # the next check asks again
    assert coordinator.errors == ["no answer to a status request in 60 s"]
    assert "no answer to a status request in 60 s" in caplog.text


def test_a_failed_status_request_reconnects(monkeypatch, caplog) -> None:  # noqa: ANN001
    coordinator, cloud, _ = _cloud(monkeypatch)
    cloud.status_error = TimeoutError("client not connected")

    async def run() -> None:
        cloud.start_subscribe(coordinator.device, None)
        coordinator._last_status_request = (
            coord_mod.time.monotonic() - CLOUD_STATUS_INTERVAL - 1
        )
        await coordinator._async_check_cloud()

    asyncio.run(run())
    assert cloud.subscribes == 2
    assert "status request failed: SnooCommandException: client not connected" in caplog.text


def test_new_cloud_tokens_reconnect_a_cloud_device(monkeypatch) -> None:  # noqa: ANN001
    coordinator, cloud, _ = _cloud(monkeypatch)

    async def run() -> None:
        cloud.start_subscribe(coordinator.device, None)
        old = cloud._mqtt_tasks[coordinator.device.serialNumber]
        await coordinator._async_cloud_tokens_refreshed()
        assert old.cancelled()

    asyncio.run(run())
    assert cloud.subscribes == 2


def test_new_cloud_tokens_leave_a_lan_device_alone(monkeypatch) -> None:  # noqa: ANN001
    coordinator, cloud, _ = _cloud(monkeypatch)
    coordinator.snoo = SnooLocalCommands(_FakeHass(), coordinator._local_client)
    asyncio.run(coordinator._async_cloud_tokens_refreshed())
    assert cloud.subscribes == 0


# -- A refused device list refreshes the cloud sign-in ------------------------


class _FakeAuth:
    def __init__(self, cloud) -> None:  # noqa: ANN001
        self.cloud = cloud
        self.refreshes = 0

    async def async_refresh(self, reason: str) -> None:
        self.refreshes += 1
        self.cloud.tokens.aws_id = "fresh-id-token"


def _fetching(monkeypatch, answers: list) -> tuple[SnooCoordinator, list[str]]:  # noqa: ANN001
    coordinator = _bare_coordinator(_ScriptedClient([]))
    coordinator.cloud = _FakeCloud()
    coordinator.cloud.tokens.aws_id = "stale-id-token"
    seen: list[str] = []

    def fake_fetch(id_token: str) -> list:
        seen.append(id_token)
        answer = answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer

    monkeypatch.setattr(coord_mod, "fetch_devices", fake_fetch)
    return coordinator, seen


def test_a_refused_device_list_refreshes_and_retries(monkeypatch) -> None:  # noqa: ANN001
    coordinator, seen = _fetching(
        monkeypatch, [SnooAuthError("Device list 403", 403), ["device"]]
    )
    coordinator._auth = _FakeAuth(coordinator.cloud)
    assert asyncio.run(coordinator._async_fetch_devices()) == ["device"]
    assert seen == ["stale-id-token", "fresh-id-token"]
    assert coordinator._auth.refreshes == 1


def test_an_unreachable_cloud_does_not_refresh(monkeypatch) -> None:  # noqa: ANN001
    coordinator, seen = _fetching(
        monkeypatch, [SnooAuthError("Cannot reach Happiest Baby API")]
    )
    coordinator._auth = _FakeAuth(coordinator.cloud)
    with pytest.raises(SnooAuthError):
        asyncio.run(coordinator._async_fetch_devices())
    assert coordinator._auth.refreshes == 0


def test_unconfirmed_updates_ask_the_cloud_every_minute(monkeypatch) -> None:  # noqa: ANN001
    coordinator, cloud, _ = _cloud(monkeypatch)
    coordinator._unhealthy_since = coord_mod.time.monotonic()

    async def run() -> None:
        cloud.start_subscribe(coordinator.device, None)
        coordinator._last_status_request = (
            coord_mod.time.monotonic() - CLOUD_CONNECTION_CHECK_INTERVAL - 1
        )
        await coordinator._async_check_cloud()

    asyncio.run(run())
    assert cloud.status_requests == 1


def test_a_missed_answer_and_the_health_check_reconnect_once(monkeypatch) -> None:  # noqa: ANN001
    # Both fire together when the status request was sent by a health check:
    # the second must not reopen the connection the first is reopening.
    coordinator, cloud, _ = _cloud(monkeypatch)

    async def run() -> None:
        cloud.start_subscribe(coordinator.device, None)
        # A real task, as python-snoo's: cancelling it takes a loop turn.
        serial = coordinator.device.serialNumber
        cloud._mqtt_tasks[serial] = asyncio.create_task(asyncio.sleep(3600))
        await asyncio.gather(
            coordinator._async_check_cloud_answer(coord_mod.time.monotonic()),
            coordinator._async_check_cloud(),
        )

    asyncio.run(run())
    assert cloud.subscribes == 2


def test_a_closed_connection_counts_as_a_problem(monkeypatch) -> None:  # noqa: ANN001
    coordinator, cloud, _ = _cloud(monkeypatch)
    asyncio.run(coordinator._async_check_cloud())
    assert coordinator.errors == ["the MQTT connection closed"]


def test_a_lan_stream_failure_counts_as_a_problem() -> None:
    refused = ConnectionRefusedError(111, "Connection refused")
    client = _ScriptedClient([[REAL_LOCAL_STATE], refused, [REAL_LOCAL_STATE]])
    coordinator = _bare_coordinator(client)
    coordinator._request_cloud_switch = lambda n, err: coordinator._stop.set()
    original = client.stream_state

    def stream_then_stop(should_stop=None):  # noqa: ANN001
        yield from original(should_stop)
        if not client.script:
            coordinator._stop.set()

    client.stream_state = stream_then_stop
    coordinator._run_stream()
    assert coordinator.errors == [
        "LAN stream: ConnectionRefusedError: [Errno 111] Connection refused"
    ]


# -- Availability: unavailable only after the grace period --------------------

from custom_components.snoo_local.coordinator import (  # noqa: E402
    CLOUD_CONNECTION_CHECK_INTERVAL,
    UNAVAILABLE_GRACE,
)


def _graced(monkeypatch) -> tuple[SnooCoordinator, list]:  # noqa: ANN001
    """A bare coordinator with the real grace logic and recorded timers."""
    coordinator = _bare_coordinator(_ScriptedClient([]))
    del coordinator._mark_unhealthy  # the real method
    timers: list = []

    def fake_call_later(hass, delay, action):  # noqa: ANN001
        entry = [delay, action, False]
        timers.append(entry)
        return lambda: entry.__setitem__(2, True)

    monkeypatch.setattr(coord_mod, "async_call_later", fake_call_later)

    def set_error(err) -> None:  # noqa: ANN001
        coordinator.errors.append(err)
        coordinator.last_update_success = False

    def set_data(data) -> None:  # noqa: ANN001
        coordinator.updates.append(data)
        coordinator.last_update_success = True

    coordinator.async_set_update_error = set_error
    coordinator.async_set_updated_data = set_data
    return coordinator, timers


def test_a_problem_marks_unavailable_only_after_the_grace(monkeypatch, caplog) -> None:  # noqa: ANN001
    coordinator, timers = _graced(monkeypatch)
    coordinator._mark_unhealthy("LAN stream: timed out")
    coordinator._mark_unhealthy("LAN state poll failed: timed out")
    assert coordinator.errors == []
    assert [t[0] for t in timers] == [UNAVAILABLE_GRACE]  # one timer, from the first
    timers[0][1](None)
    assert [str(e) for e in coordinator.errors] == ["LAN state poll failed: timed out"]
    assert "marking its entities unavailable" in caplog.text


def test_a_state_within_the_grace_keeps_the_entities_available(monkeypatch) -> None:  # noqa: ANN001
    coordinator, timers = _graced(monkeypatch)
    coordinator._mark_unhealthy("LAN stream: timed out")
    coordinator._on_lan_data(SnooData.from_dict(REAL_LOCAL_STATE))
    assert timers[0][2]  # cancelled
    timers[0][1](None)  # even if it fired anyway
    assert coordinator.errors == []
    assert coordinator._unhealthy_since is None


def test_a_state_after_the_grace_makes_them_available_again(monkeypatch, caplog) -> None:  # noqa: ANN001
    coordinator, timers = _graced(monkeypatch)
    coordinator._mark_unhealthy("no answer to a status request in 60 s")
    timers[0][1](None)
    assert not coordinator.last_update_success
    coordinator._on_cloud_data(SnooData.from_dict(REAL_LOCAL_STATE))
    assert coordinator.last_update_success
    assert "updates are flowing again" in caplog.text


def test_a_lan_poll_while_unavailable_restores_the_entities(monkeypatch) -> None:  # noqa: ANN001
    coordinator, timers = _graced(monkeypatch)
    client = coordinator._local_client
    coordinator.snoo = SnooLocalCommands(_FakeHass(), client)
    coordinator.data = SnooData.from_dict(REAL_LOCAL_STATE)
    coordinator._mark_unhealthy("LAN stream: timed out")
    timers[0][1](None)
    asyncio.run(coordinator._async_check_lan())
    assert coordinator.last_update_success
    assert len(coordinator.updates) == 1
    assert coordinator._unhealthy_since is None


def test_a_matching_lan_poll_confirms_updates(monkeypatch) -> None:  # noqa: ANN001
    coordinator, timers = _graced(monkeypatch)
    client = coordinator._local_client
    coordinator.snoo = SnooLocalCommands(_FakeHass(), client)
    coordinator.data = SnooData.from_dict(REAL_LOCAL_STATE)
    coordinator._mark_unhealthy("LAN stream: timed out")
    asyncio.run(coordinator._async_check_lan())
    assert timers[0][2]
    assert coordinator.updates == []  # nothing new to show


def test_no_grace_timer_after_unload(monkeypatch) -> None:  # noqa: ANN001
    coordinator, timers = _graced(monkeypatch)
    coordinator._stop.set()
    coordinator._mark_unhealthy("LAN stream: timed out")
    assert timers == []
