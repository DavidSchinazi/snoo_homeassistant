"""Tests for the vendored SNOO local client (standard library only, no HA).

These drive :class:`snoo_local.SnooLocalDevice` through a fake socket so they
run anywhere — including on the Pi's Python — without a device or Home
Assistant installed.
"""

from __future__ import annotations

import json
import socket

import pytest

import snoo_local as sl

SAMPLE_STATE = {
    "state_machine": {
        "state": "LEVEL2",
        "is_active_session": True,
        "sticky_white_noise": "on",
    },
    "rx_signal": {"rssi": -56},
}


class FakeSocket:
    """Minimal socket stand-in: hands back canned chunks, records what was sent."""

    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = list(chunks)
        self.sent = b""

    def sendall(self, data: bytes) -> None:
        self.sent += data

    def settimeout(self, _timeout: float) -> None:
        pass

    def recv(self, _n: int) -> bytes:
        if self._chunks:
            return self._chunks.pop(0)
        raise socket.timeout()

    def close(self) -> None:
        pass


def _device_with(chunks: list[bytes]) -> tuple[sl.SnooLocalDevice, FakeSocket]:
    device = sl.SnooLocalDevice("1.2.3.4", "TOK", "Snoo_x.local")
    fake = FakeSocket(chunks)
    device._connect = lambda: fake  # type: ignore[method-assign]
    return device, fake


def _sse(payload: dict) -> bytes:
    return (
        b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n\r\n"
        b"data: " + json.dumps(payload).encode() + b"\n\n"
    )


def test_get_state_parses_sse_event() -> None:
    device, fake = _device_with([_sse(SAMPLE_STATE), b""])
    assert device.get_state() == SAMPLE_STATE
    assert b"GET /state HTTP/1.1" in fake.sent
    assert b"X-Auth-Token: TOK" in fake.sent
    assert b"Accept: text/event-stream" in fake.sent


def test_stream_state_yields_multiple_events() -> None:
    a = {"state_machine": {"state": "BASELINE"}}
    b = {"state_machine": {"state": "LEVEL1"}}
    device, _ = _device_with([_sse(a), _sse(b), b""])
    events = list(device.stream_state())
    assert events == [a, b]


def test_set_level_posts_go_to_state() -> None:
    device, fake = _device_with([b"HTTP/1.1 200 OK\r\n\r\n{\"result\":\"ok\"}", b""])
    result = device.set_level("2")
    assert b"POST /command" in fake.sent
    assert b'"command": "go_to_state"' in fake.sent
    assert b'"state": "LEVEL2"' in fake.sent
    assert result["status"] == 200


def test_commands_map_to_expected_payloads() -> None:
    for call, needle in (
        (lambda d: d.start(), b'"command": "start_snoo"'),
        (lambda d: d.stop(), b'"state": "ONLINE"'),
        (lambda d: d.set_white_noise(True), b'"sticky_white_noise": "on"'),
        (lambda d: d.set_white_noise(False), b'"sticky_white_noise": "off"'),
    ):
        device, fake = _device_with([b"HTTP/1.1 200 OK\r\n\r\n{}", b""])
        call(device)
        assert needle in fake.sent


def test_non_2xx_raises() -> None:
    device, _ = _device_with([b"HTTP/1.1 401 Unauthorized\r\n\r\nnope", b""])
    with pytest.raises(sl.SnooLocalError):
        device.start()


def test_unknown_level_rejected() -> None:
    device, _ = _device_with([b"HTTP/1.1 200 OK\r\n\r\n{}", b""])
    with pytest.raises(sl.SnooLocalError):
        device.set_level("11")


def test_level_map_round_trips() -> None:
    # Every option maps to an arg, and the device turns that arg into a state.
    for option, arg in sl.LEVELS.items():
        assert arg in ("BASELINE", "LEVEL1", "LEVEL2", "LEVEL3", "LEVEL4")
