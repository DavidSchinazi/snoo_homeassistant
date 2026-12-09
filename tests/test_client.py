"""Tests for the vendored SNOO local client (standard library only, no HA).

These drive :class:`snoo_local.SnooLocalDevice` through a fake socket so they
run anywhere — including on the Pi's Python — without a device or Home
Assistant installed.
"""

from __future__ import annotations

import base64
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
        self.options: dict[tuple[int, int], int] = {}

    def setsockopt(self, level: int, option: int, value: int) -> None:
        self.options[(level, option)] = value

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


def test_get_state_without_an_event_raises_no_state() -> None:
    # How the device answers a /state request whose token it rejects.
    device, _ = _device_with([b"HTTP/1.1 200 OK\r\n\r\n", b""])
    with pytest.raises(sl.SnooLocalNoStateError):
        device.get_state()


def test_stream_enables_tcp_keepalive() -> None:
    # An idle SNOO sends nothing, so keepalive is what notices a dead peer.
    device, fake = _device_with([_sse(SAMPLE_STATE), b""])
    device.get_state()
    assert fake.options[(socket.SOL_SOCKET, socket.SO_KEEPALIVE)] == 1
    if hasattr(socket, "TCP_KEEPINTVL"):
        assert fake.options[(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL)] == (
            sl.KEEPALIVE_INTERVAL
        )


def test_keepalive_on_a_real_socket() -> None:
    # The options must be accepted by this platform's kernel.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sl.enable_keepalive(sock)
        assert sock.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE)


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


# Shape taken from a real /hds/me/v11/devices response: note there is NO "id"
# field — the device's LAN name is derived from the first 4 serial digits.
SAMPLE_DEVICES = {
    "snoo": [
        {
            "serialNumber": "3286204726327812",
            "name": "Harrison's SNOO",
            "firmwareVersion": "v1.15.08",
            "localConnection": {
                "token": "a-local-token",
                "tokenExpiry": "1799999999",
                "certFp": "abc123==",
            },
        },
        {  # no local token -> skipped
            "serialNumber": "0594111111111111",
            "name": "Other",
            "localConnection": {},
        },
    ]
}


def test_parse_devices_derives_lan_name_from_serial() -> None:
    devices = sl.parse_devices(SAMPLE_DEVICES)
    assert len(devices) == 1  # the token-less device is skipped
    dev = devices[0]
    assert dev.serial == "3286204726327812"
    assert dev.name == "Harrison's SNOO"
    assert dev.local_token == "a-local-token"
    assert dev.cert_fp == "abc123=="
    assert dev.token_expiry == "1799999999"
    # The crux: Snoo_<first 4 of serial>, matching the mDNS advertisement.
    assert dev.mdns_id == "3286"
    assert dev.instance_name == "Snoo_3286"
    assert dev.sni == "Snoo_3286.local"


def test_parse_devices_skips_unusable() -> None:
    assert sl.parse_devices({}) == []
    assert sl.parse_devices({"snoo": [{"serialNumber": "12"}]}) == []  # no token
    # Token present but serial too short to derive a LAN name -> skipped.
    assert sl.parse_devices(
        {"snoo": [{"serialNumber": "12", "localConnection": {"token": "x"}}]}
    ) == []


def test_token_fingerprint_hides_token() -> None:
    token = "eyJhbGciOiJSUzI1NiJ9.payload.signature1234"
    fp = sl.token_fingerprint(token)
    assert fp.startswith("...1234 (sha256:")
    assert f"len {len(token)}" in fp
    assert "payload" not in fp
    assert sl.token_fingerprint(token + "x") != fp
    assert sl.token_fingerprint("") == "<none>"
    assert sl.token_fingerprint(None) == "<none>"


def test_rejected_command_logs_full_response(caplog) -> None:  # noqa: ANN001
    body = b'{"error":"unauthorized","detail":"' + b"x" * 3000 + b'"}'
    reply = (
        b"HTTP/1.1 401 Unauthorized\r\nContent-Type: application/json\r\n\r\n" + body
    )
    # Split across reads, and longer than the old 2000-byte cap.
    device, _ = _device_with([reply[:1500], reply[1500:], b""])
    with caplog.at_level("WARNING"), pytest.raises(sl.SnooLocalResponseError) as exc:
        device.start()
    assert exc.value.status == 401
    assert exc.value.response == reply.decode()
    assert "Content-Type: application/json" in caplog.text
    assert "x" * 3000 in caplog.text
    assert f"{len(reply)} bytes" in caplog.text


def test_empty_reply_is_a_response_error(caplog) -> None:  # noqa: ANN001
    device, _ = _device_with([b""])
    with caplog.at_level("WARNING"), pytest.raises(sl.SnooLocalResponseError) as exc:
        device.start()
    assert exc.value.status == 0
    assert "(0 bytes): ''" in caplog.text


# Two throwaway self-signed certs made with openssl for these tests: the same
# P-256 key, re-issued with different validity dates and serials, the way the
# SNOO re-issues its cert. Expected values come from openssl, not our parser:
#   openssl x509 -pubkey -noout | openssl pkey -pubin -outform DER | sha256
TEST_CERT_A = base64.b64decode(
    "MIIBhTCCASqgAwIBAgIUO2Rm0EsiAKYZzIbuoAU9en7pcKswCgYIKoZIzj0EAwIwGjEYMBYG"
    "A1UEAwwPU25vb190ZXN0LmxvY2FsMB4XDTI2MTIwODAyNDIwMFoXDTM2MTIwNTAyNDIwMFow"
    "GjEYMBYGA1UEAwwPU25vb190ZXN0LmxvY2FsMFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAE"
    "gHVwwxGmbMCMANnxtiFXsU4C96eH1M+/kHQmv/5fN7rkPphaP12F34n1RpXheCXN5gKcMJ8U"
    "zt8awt0aWR+wh6NOMEwwHQYDVR0OBBYEFB/QaNqtH+xukNEVjguEEU0N2NzuMA8GA1UdEwEB"
    "/wQFMAMBAf8wGgYDVR0RBBMwEYIPU25vb190ZXN0LmxvY2FsMAoGCCqGSM49BAMCA0kAMEYC"
    "IQCApUztD/6J9an8LGfdWG111YrmX/sKF39twOpgWUPKeAIhANXdclPQdYtDDeBCltC7gzEp"
    "iQZ9VRzDi4oQKVSIcMK1"
)
TEST_CERT_B = base64.b64decode(
    "MIIBaDCCAQ6gAwIBAgIUFjBbhcxFXf2KCoYp0UW7rlUzMxgwCgYIKoZIzj0EAwIwGjEYMBYG"
    "A1UEAwwPU25vb190ZXN0LmxvY2FsMB4XDTI2MTIwODAyNDIwMFoXDTI3MDEwNzAyNDIwMFow"
    "GjEYMBYGA1UEAwwPU25vb190ZXN0LmxvY2FsMFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAE"
    "gHVwwxGmbMCMANnxtiFXsU4C96eH1M+/kHQmv/5fN7rkPphaP12F34n1RpXheCXN5gKcMJ8U"
    "zt8awt0aWR+wh6MyMDAwHQYDVR0OBBYEFB/QaNqtH+xukNEVjguEEU0N2NzuMA8GA1UdEwEB"
    "/wQFMAMBAf8wCgYIKoZIzj0EAwIDSAAwRQIhAKfclO0NDD+FG45iV4xJ2gVw0sn1SflT+Pja"
    "HsAnbEgIAiATl1lhJKKQMN1+e8saqfAyDNQpVIYwxgNhKXVBOPCShA=="
)
TEST_SPKI_FP = "exn1xcpMGZk6TVkSO/SpNhmzBAwTGASlk89q0rIh3os="
TEST_CERT_A_FULL_FP = "5kx7fpkonRS4y7ZTtAsG/OWjT9hZbUhzNoNkqEVNGCs="


def test_spki_fingerprint_matches_openssl() -> None:
    assert sl.spki_fingerprint_b64(TEST_CERT_A) == TEST_SPKI_FP
    # The pin is over the key, not the whole cert...
    assert sl.spki_fingerprint_b64(TEST_CERT_A) != TEST_CERT_A_FULL_FP
    # ...so a re-issued cert with the same key still matches.
    assert sl.spki_fingerprint_b64(TEST_CERT_B) == TEST_SPKI_FP


@pytest.mark.parametrize(
    "der", [b"", b"\x30", b"\x02\x01\x00", TEST_CERT_A[:60], TEST_CERT_A[:200]]
)
def test_spki_fingerprint_rejects_malformed(der: bytes) -> None:
    with pytest.raises(ValueError):
        sl.spki_fingerprint_b64(der)


def test_pin_match_passes(caplog) -> None:  # noqa: ANN001
    device = sl.SnooLocalDevice("1.2.3.4", "TOK", "Snoo_x.local", cert_fp=TEST_SPKI_FP)
    with caplog.at_level("INFO"):
        device._check_pin(TEST_CERT_B)
    assert "matches the cloud pin" in caplog.text


def test_pin_mismatch_raises() -> None:
    device = sl.SnooLocalDevice(
        "1.2.3.4", "TOK", "Snoo_x.local", cert_fp=TEST_CERT_A_FULL_FP
    )
    with pytest.raises(sl.SnooLocalPinError):
        device._check_pin(TEST_CERT_A)


def test_unparseable_cert_fails_the_pin() -> None:
    device = sl.SnooLocalDevice("1.2.3.4", "TOK", "Snoo_x.local", cert_fp=TEST_SPKI_FP)
    with pytest.raises(sl.SnooLocalPinError):
        device._check_pin(b"garbage")


def test_unparseable_cert_without_pin_is_allowed() -> None:
    device = sl.SnooLocalDevice("1.2.3.4", "TOK", "Snoo_x.local")
    device._check_pin(b"garbage")  # no pin to enforce: logged, not raised


def test_no_pin_only_logs(caplog) -> None:  # noqa: ANN001
    device = sl.SnooLocalDevice("1.2.3.4", "TOK", "Snoo_x.local")
    with caplog.at_level("INFO"):
        device._check_pin(TEST_CERT_A)
    assert TEST_SPKI_FP in caplog.text
    assert "not checked" in caplog.text
