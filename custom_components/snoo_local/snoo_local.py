"""Dependency-free client for the SNOO Smart Sleeper's local HTTPS API.

This module is vendored into the integration on purpose: it uses only the
Python standard library (``ssl``, ``socket``, ``urllib``), so the custom
component can be dropped into ``custom_components/snoo_local`` and loaded with no
``pip install`` step — which is what makes the symlink + ``git pull`` + restart
workflow on a Dockerised Home Assistant work.

Two layers:

* Cloud (token minting): :func:`cognito_login` / :func:`cognito_refresh` authenticate
  against Happiest Baby's Amazon Cognito pool, and :func:`fetch_devices` reads
  the account's devices to obtain, per SNOO, the ``localConnection`` block that
  holds the long-lived local ``token`` and the device's public-key pin
  (``certFp``). This is the only reason the cloud is contacted (at setup, and
  again by the HA layer to refresh the token before it expires or after a
  failed command); the token it returns is what unlocks the on-device API
  below.

* Local (every command / state read): :class:`SnooLocalDevice` talks to the
  SNOO's on-device HTTPS server on port 8443 over the LAN. ``GET /state`` is a
  Server-Sent-Events stream; ``POST /command`` runs the device's local command
  allowlist (start, go_to_state, sticky white noise, ...).

Nothing here is Home-Assistant-specific; the HA layer wraps these calls in the
executor and turns the SSE stream into entity updates.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import socket
import ssl
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable, Iterator

_LOGGER = logging.getLogger(__name__)

# --- Happiest Baby cloud constants -----------------------------------------

COGNITO_URL = "https://cognito-idp.us-east-1.amazonaws.com/"
COGNITO_CLIENT_ID = "6kqofhc8hm394ielqdkvli0oea"
API_BASE = "https://api-us-east-1-prod.happiestbaby.com"

LOCAL_PORT = 8443

# Accepted ``level`` inputs mapped to the device's state-machine state names.
LEVELS: dict[str, str] = {
    "baseline": "BASELINE",
    "0": "BASELINE",
    "1": "LEVEL1",
    "2": "LEVEL2",
    "3": "LEVEL3",
    "4": "LEVEL4",
}


class SnooAuthError(Exception):
    """Cloud authentication failed (bad credentials, MFA, expired refresh).

    ``status`` is the HTTP status when the cloud answered with an error, else
    ``None`` (e.g. it could not be reached).
    """

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class SnooLocalError(Exception):
    """Talking to the device's local API failed."""


class SnooLocalPinError(SnooLocalError):
    """The device's TLS public key does not match the cloud's ``certFp`` pin."""


class SnooLocalNoStateError(SnooLocalError):
    """The device accepted the connection but sent no state.

    This is how it answers a ``/state`` request whose token it rejects.
    """


class SnooLocalResponseError(SnooLocalError):
    """The device answered a command with a non-2xx (or unparseable) response.

    ``status`` is the HTTP status code (0 when there was no parseable status
    line, e.g. the device closed the connection without answering) and
    ``response`` is the device's full raw reply, headers and body.
    """

    def __init__(self, message: str, status: int, response: str) -> None:
        super().__init__(message)
        self.status = status
        self.response = response


# Upper bound on how much of a command reply we read (a real reply is tiny;
# this only stops a misbehaving peer from growing the buffer without end).
MAX_RESPONSE_BYTES = 1 << 20

# TCP keepalive on the long-lived /state stream. An idle SNOO sends nothing
# (no SSE heartbeat), so without this a device that drops off the network
# without a reset leaves the stream waiting forever. With it the kernel probes
# after KEEPALIVE_IDLE quiet seconds and fails the read after KEEPALIVE_COUNT
# unanswered probes, i.e. about a minute.
KEEPALIVE_IDLE = 30
KEEPALIVE_INTERVAL = 10
KEEPALIVE_COUNT = 3


def enable_keepalive(sock: socket.socket) -> None:
    """Turn on TCP keepalive with the timings above (best effort per option)."""
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    # Linux names the idle time TCP_KEEPIDLE, macOS TCP_KEEPALIVE.
    idle = getattr(socket, "TCP_KEEPIDLE", None) or getattr(
        socket, "TCP_KEEPALIVE", None
    )
    for option, value in (
        (idle, KEEPALIVE_IDLE),
        (getattr(socket, "TCP_KEEPINTVL", None), KEEPALIVE_INTERVAL),
        (getattr(socket, "TCP_KEEPCNT", None), KEEPALIVE_COUNT),
    ):
        if option is None:
            continue
        try:
            sock.setsockopt(socket.IPPROTO_TCP, option, value)
        except OSError:
            pass


# --- Cloud: mint the local token (one-time) --------------------------------


def _cognito(auth_flow: str, params: dict[str, str]) -> dict[str, Any]:
    body = json.dumps(
        {
            "AuthFlow": auth_flow,
            "ClientId": COGNITO_CLIENT_ID,
            "AuthParameters": params,
        }
    ).encode()
    req = urllib.request.Request(
        COGNITO_URL,
        data=body,
        headers={
            "content-type": "application/x-amz-json-1.1",
            "x-amz-target": "AWSCognitoIdentityProviderService.InitiateAuth",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as exc:
        detail = exc.read()[:300].decode(errors="replace")
        raise SnooAuthError(f"Cognito {exc.code}: {detail}") from exc
    except OSError as exc:
        raise SnooAuthError(f"Cannot reach Cognito: {exc}") from exc


def cognito_login(email: str, password: str) -> dict[str, Any]:
    """Log in with email + password; return the AuthenticationResult.

    The result holds ``IdToken`` (used to call the Happiest Baby API) and
    ``RefreshToken`` (store this, not the password, to re-authenticate later).
    """
    res = _cognito("USER_PASSWORD_AUTH", {"USERNAME": email, "PASSWORD": password})
    if "ChallengeName" in res:
        raise SnooAuthError(f"Account requires a challenge: {res['ChallengeName']}")
    auth = res.get("AuthenticationResult")
    if not auth:
        raise SnooAuthError(f"Login failed: {json.dumps(res)[:200]}")
    return auth


def cognito_refresh(refresh_token: str) -> dict[str, Any]:
    """Exchange a refresh token for a fresh AuthenticationResult (no password)."""
    res = _cognito("REFRESH_TOKEN_AUTH", {"REFRESH_TOKEN": refresh_token})
    auth = res.get("AuthenticationResult")
    if not auth:
        raise SnooAuthError(f"Refresh failed: {json.dumps(res)[:200]}")
    # A refresh response doesn't echo the refresh token back; keep the old one.
    auth.setdefault("RefreshToken", refresh_token)
    return auth


@dataclass
class SnooDevice:
    """A SNOO as described by the cloud, with its local-connection details."""

    serial: str
    name: str
    local_token: str
    cert_fp: str = ""
    token_expiry: str = ""
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def mdns_id(self) -> str:
        """Short id the SNOO uses on the LAN: the first 4 digits of the serial.

        The cloud device record has **no** ``id`` field — only ``serialNumber``
        (e.g. ``3286204726327812``). The device advertises itself over mDNS as
        ``Snoo_<first-4-of-serial>._snoo._tcp.local.`` (with a matching
        ``id=<first-4>`` TXT record), and its certificate CN / SRV target host is
        ``Snoo_<first-4>.local``. Verified against real devices: serial
        ``3286…`` -> ``Snoo_3286``.
        """
        return self.serial[:4]

    @property
    def instance_name(self) -> str:
        """mDNS service instance name, e.g. ``Snoo_3286``."""
        return f"Snoo_{self.mdns_id}"

    @property
    def sni(self) -> str:
        """TLS server name / cert CN the device presents (``Snoo_<id>.local``)."""
        return f"{self.instance_name}.local"


def parse_devices(data: dict[str, Any]) -> list[SnooDevice]:
    """Turn a ``/devices`` response body into :class:`SnooDevice` objects.

    Split out from :func:`fetch_devices` so this (network-free) parsing can be
    unit-tested against a captured response shape. A device is included only if
    it has a local token and a serial long enough to derive its LAN name from.
    """
    devices: list[SnooDevice] = []
    for dev in data.get("snoo", []):
        local = dev.get("localConnection") or {}
        token = local.get("token")
        serial = str(dev.get("serialNumber", ""))
        if not token or len(serial) < 4:
            continue
        devices.append(
            SnooDevice(
                serial=serial,
                name=dev.get("name", "SNOO"),
                local_token=token,
                cert_fp=local.get("certFp", ""),
                token_expiry=str(local.get("tokenExpiry", "")),
                raw=dev,
            )
        )
    return devices


def fetch_devices(id_token: str) -> list[SnooDevice]:
    """Fetch the account's SNOOs and their local-connection tokens.

    ``id_token`` is the Cognito ``IdToken`` from login/refresh.
    """
    req = urllib.request.Request(
        f"{API_BASE}/hds/me/v11/devices",
        headers={"authorization": f"Bearer {id_token}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.load(resp)
    except urllib.error.HTTPError as exc:
        detail = exc.read()[:200].decode(errors="replace")
        raise SnooAuthError(f"Device list {exc.code}: {detail}", exc.code) from exc
    except OSError as exc:
        raise SnooAuthError(f"Cannot reach Happiest Baby API: {exc}") from exc
    return parse_devices(data)


# --- Local: talk to the device on the LAN ----------------------------------


def token_fingerprint(token: str | None) -> str:
    """Return a loggable stand-in for a secret token, never the token itself.

    Shows the last four characters (enough to match against a token seen
    elsewhere) plus a short SHA-256 prefix and the length (so a changed token is
    obvious even when its tail happens to match). JWTs all start ``eyJ``, so a
    prefix would be useless.
    """
    if not token:
        return "<none>"
    digest = hashlib.sha256(token.encode()).hexdigest()[:8]
    return f"...{token[-4:]} (sha256:{digest}, len {len(token)})"


def _der_tlv(buf: bytes, i: int) -> tuple[int, int, int]:
    """Read the DER element at ``buf[i]``: return ``(tag, content_start, end)``."""
    if i + 2 > len(buf):
        raise ValueError("truncated DER")
    tag, length = buf[i], buf[i + 1]
    i += 2
    if length & 0x80:
        n = length & 0x7F
        if n == 0 or n > 4 or i + n > len(buf):
            raise ValueError("bad DER length")
        length = int.from_bytes(buf[i : i + n], "big")
        i += n
    if i + length > len(buf):
        raise ValueError("truncated DER")
    return tag, i, i + length


def _spki_der(cert_der: bytes) -> bytes:
    """Return the DER ``SubjectPublicKeyInfo`` of a DER X.509 certificate.

    A tiny stdlib-only walk of ``Certificate -> tbsCertificate``: skip the
    optional ``[0] version``, then serial, signature algorithm, issuer,
    validity and subject; the next element is the SPKI. Raises ``ValueError``
    on anything malformed.
    """
    tag, start, _ = _der_tlv(cert_der, 0)  # Certificate SEQUENCE
    if tag != 0x30:
        raise ValueError("certificate is not a SEQUENCE")
    tag, i, tbs_end = _der_tlv(cert_der, start)  # tbsCertificate SEQUENCE
    if tag != 0x30:
        raise ValueError("tbsCertificate is not a SEQUENCE")
    tag, _, end = _der_tlv(cert_der, i)
    if tag == 0xA0:  # [0] EXPLICIT version
        i = end
    for _ in range(5):  # serial, signature, issuer, validity, subject
        _, _, i = _der_tlv(cert_der, i)
    tag, _, end = _der_tlv(cert_der, i)
    if tag != 0x30 or end > tbs_end:
        raise ValueError("SubjectPublicKeyInfo not found")
    return cert_der[i:end]


def spki_fingerprint_b64(cert_der: bytes) -> str:
    """Base64 SHA-256 of the cert's public key (SPKI) — the cloud's ``certFp``.

    This is the OkHttp / HPKP style public-key pin. It is *not* the hash of
    the whole certificate: the SNOO re-issues its cert (new validity dates)
    while keeping its key, and the cloud records the key's hash.
    """
    return base64.b64encode(hashlib.sha256(_spki_der(cert_der)).digest()).decode()


class SnooLocalDevice:
    """Talks to one SNOO's on-device HTTPS API (port 8443) over the LAN.

    All methods are blocking (plain sockets); the Home Assistant layer runs
    them in the executor. ``host`` is the device IP; ``token`` is the
    ``localConnection.token`` from :func:`fetch_devices`; ``sni`` is the TLS
    server name (``Snoo_<id>.local``); ``cert_fp`` is the cloud's ``certFp``,
    the base64 SHA-256 of the device cert's public key (SPKI). When set, every
    connection is checked against it before the token is sent (public-key
    pinning), which authenticates the device without a CA its cert chains to.
    """

    def __init__(
        self,
        host: str,
        token: str,
        sni: str,
        cert_fp: str = "",
        port: int = LOCAL_PORT,
        connect_timeout: float = 10.0,
    ) -> None:
        self.host = host
        self.token = token
        self.sni = sni
        self.cert_fp = cert_fp
        self.port = port
        self.connect_timeout = connect_timeout
        self._fp_logged = False
        # The device cert is HBI-CA-signed and we don't have that CA, so build
        # a bare client context with CA and hostname verification off;
        # _check_pin authenticates the device by its public key instead.
        # Note we deliberately do NOT use ssl.create_default_context(): that
        # loads the system trust store (load_default_certs), a blocking
        # filesystem call Home Assistant forbids on the event loop — and one we
        # never use, since there is no CA to verify against.
        self._ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        self._ctx.check_hostname = False
        self._ctx.verify_mode = ssl.CERT_NONE

    def _connect(self) -> ssl.SSLSocket:
        raw = socket.create_connection((self.host, self.port), timeout=self.connect_timeout)
        try:
            sock = self._ctx.wrap_socket(raw, server_hostname=self.sni)
        except OSError as exc:
            raw.close()
            raise SnooLocalError(f"TLS handshake with {self.host} failed: {exc}") from exc
        try:
            self._check_pin(sock.getpeercert(binary_form=True) or b"")
        except SnooLocalError:
            sock.close()
            raise
        return sock

    def _check_pin(self, cert_der: bytes) -> None:
        """Verify the device's public key against ``cert_fp`` (when set).

        Runs before any request, so the local token is never sent to a device
        that fails the pin. With no ``cert_fp`` the key is only logged.
        """
        try:
            got = spki_fingerprint_b64(cert_der)
        except ValueError as exc:
            if not self.cert_fp:
                if not self._fp_logged:
                    _LOGGER.warning(
                        "SNOO %s TLS certificate unparseable (%s); no cloud pin, "
                        "not checked",
                        self.sni,
                        exc,
                    )
                    self._fp_logged = True
                return
            raise SnooLocalPinError(
                f"{self.sni} sent an unparseable TLS certificate: {exc}"
            ) from exc
        if self.cert_fp and got != self.cert_fp:
            _LOGGER.warning(
                "SNOO %s TLS public key %s does not match the cloud pin %s; "
                "refusing to send the token (host %s)",
                self.sni,
                got,
                self.cert_fp,
                self.host,
            )
            raise SnooLocalPinError(
                f"{self.sni} TLS public key {got} does not match pin {self.cert_fp}"
            )
        if not self._fp_logged:
            _LOGGER.info(
                "SNOO %s local TLS public key %s (%s)",
                self.sni,
                got,
                "matches the cloud pin" if self.cert_fp else "no cloud pin, not checked",
            )
            self._fp_logged = True

    def _headers(self, extra: str = "") -> str:
        return (
            f"Host: {self.sni}\r\n"
            f"X-Auth-Token: {self.token}\r\n"
            f"{extra}"
        )

    def send_command(self, command: str, **extra: Any) -> dict[str, Any]:
        """POST a command to the device's local allowlist.

        Returns ``{"status": <http code>, "body": <text>}``; raises
        :class:`SnooLocalError` on a non-2xx response.
        """
        payload = {"command": command, **extra}
        body = json.dumps(payload).encode()
        _LOGGER.debug(
            "SNOO %s local POST /command %s via %s with token %s",
            self.sni,
            payload,
            self.host,
            token_fingerprint(self.token),
        )
        sock = self._connect()
        try:
            request = (
                "POST /command HTTP/1.1\r\n"
                + self._headers(
                    "Content-Type: application/json\r\n"
                    f"Content-Length: {len(body)}\r\n"
                    "Connection: close\r\n"
                )
                + "\r\n"
            ).encode() + body
            sock.sendall(request)
            sock.settimeout(6)
            buf = b""
            try:
                while len(buf) < MAX_RESPONSE_BYTES:
                    chunk = sock.recv(4096)
                    if not chunk:
                        break
                    buf += chunk
            except socket.timeout:
                pass
        finally:
            sock.close()

        status_line = buf.split(b"\r\n", 1)[0].decode(errors="replace")
        text = buf.split(b"\r\n\r\n", 1)[-1].decode(errors="replace").strip()
        code = 0
        parts = status_line.split()
        if len(parts) >= 2 and parts[1].isdigit():
            code = int(parts[1])
        if not 200 <= code < 300:
            response = buf.decode(errors="replace")
            # Log the device's whole reply, headers included, verbatim (repr
            # so an empty reply or stray control bytes are visible).
            _LOGGER.warning(
                "SNOO %s local %s rejected; full response (%d bytes): %r",
                self.sni,
                command,
                len(buf),
                response,
            )
            raise SnooLocalResponseError(
                f"{command} -> {status_line!r} {text[:300]!r}", code, response
            )
        _LOGGER.debug("SNOO %s local %s -> %s %s", self.sni, command, code, text)
        return {"status": code, "body": text}

    def get_state(self, timeout: float = 8.0) -> dict[str, Any]:
        """Return a single current-state snapshot (reads one SSE event)."""
        for state in self.stream_state(read_timeout=2.0, idle_limit=timeout):
            return state
        raise SnooLocalNoStateError("No state received from device")

    def stream_state(
        self,
        read_timeout: float = 2.0,
        idle_limit: float | None = None,
        should_stop: "Callable[[], bool] | None" = None,
    ) -> Iterator[dict[str, Any]]:
        """Yield decoded state dicts from the device's ``/state`` SSE stream.

        Runs until the socket closes, or (when ``idle_limit`` is set) that many
        seconds pass with no complete event, or (when ``should_stop`` is given)
        it returns True. ``should_stop`` is checked on every read and on every
        idle tick, so a caller can stop the stream within ``read_timeout``
        seconds even when no events are arriving — the HA layer uses this to
        tear the background reader down cleanly on unload.
        """
        import time

        _LOGGER.debug(
            "SNOO %s local GET /state via %s with token %s",
            self.sni,
            self.host,
            token_fingerprint(self.token),
        )
        sock = self._connect()
        enable_keepalive(sock)
        request = (
            "GET /state HTTP/1.1\r\n"
            + self._headers(
                "Accept: text/event-stream\r\n"
                "Connection: keep-alive\r\n"
            )
            + "\r\n"
        ).encode()
        sock.sendall(request)
        sock.settimeout(read_timeout)
        buf = b""
        headers_done = False
        last = time.monotonic()
        try:
            while True:
                if should_stop is not None and should_stop():
                    break
                try:
                    chunk = sock.recv(4096)
                    if not chunk:
                        break
                    buf += chunk
                    last = time.monotonic()
                except socket.timeout:
                    if should_stop is not None and should_stop():
                        break
                    if idle_limit is not None and time.monotonic() - last > idle_limit:
                        break
                    continue
                if not headers_done and b"\r\n\r\n" in buf:
                    buf = buf.split(b"\r\n\r\n", 1)[1]
                    headers_done = True
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    line = line.strip()
                    if line.startswith(b"data:"):
                        try:
                            yield json.loads(line[5:].strip())
                        except json.JSONDecodeError:
                            continue
        finally:
            sock.close()

    # -- Convenience wrappers over the local command allowlist --------------

    def start(self) -> dict[str, Any]:
        """Start a soothing session."""
        return self.send_command("start_snoo")

    def stop(self) -> dict[str, Any]:
        """Stop / return to idle."""
        return self.send_command("go_to_state", state="ONLINE")

    def go_to_state(self, state: str) -> dict[str, Any]:
        """Transition to a named state-machine state."""
        return self.send_command("go_to_state", state=state)

    def set_level(self, level: str) -> dict[str, Any]:
        """Set the soothing level. ``level`` is one of :data:`LEVELS`' keys."""
        key = str(level).lower()
        if key not in LEVELS:
            raise SnooLocalError(f"Unknown level {level!r}; use {sorted(LEVELS)}")
        return self.go_to_state(LEVELS[key])

    def weaning_baseline(self) -> dict[str, Any]:
        """Go to the weaning baseline."""
        return self.go_to_state("WEANING_BASELINE")

    def set_white_noise(self, on: bool) -> dict[str, Any]:
        """Turn sticky white noise on or off."""
        return self.send_command(
            "set_sticky_white_noise", sticky_white_noise="on" if on else "off"
        )
