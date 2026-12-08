#!/usr/bin/env python3
"""Developer CLI for the vendored SNOO local client — test from the Mac.

Exercises exactly the code the Home Assistant integration uses
(``custom_components/snoo_local/snoo_local.py``), so anything that works here
will work in HA. It is a dev tool only and is not loaded by Home Assistant.

First run ``login`` once: it authenticates to the Happiest Baby cloud, caches
your Cognito *refresh token* (never the password) and the discovered device's
local token + public-key pin (``certFp``) to files OUTSIDE the repo
(``~/.snoo_ha/``), then every other command talks only to the device on the
LAN.

    python3 tools/snoo_cli.py login                 # one-time cloud login
    python3 tools/snoo_cli.py state                 # one snapshot
    python3 tools/snoo_cli.py monitor               # live SSE stream
    python3 tools/snoo_cli.py start
    python3 tools/snoo_cli.py level 2
    python3 tools/snoo_cli.py whitenoise on
    python3 tools/snoo_cli.py stop

The device address defaults to its mDNS name (e.g. Snoo_3286.local, which macOS
resolves via Bonjour); override per run with SNOO_IP=... (an IP or hostname).
Cache dir: $SNOO_HA_HOME (fallback ~/.snoo_ha).
"""

from __future__ import annotations

import getpass
import json
import os
import stat
import sys
import time
from pathlib import Path

# Make the vendored client importable without installing anything.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "custom_components" / "snoo_local"))

import snoo_local  # noqa: E402

HOME = Path(os.environ.get("SNOO_HA_HOME", os.path.expanduser("~/.snoo_ha")))
AUTH_CACHE = HOME / "auth.json"
DEVICE_CACHE = HOME / "device.json"
DEFAULT_IP = os.environ.get("SNOO_IP", "192.168.2.10")


def _save_private(path: Path, obj: dict) -> None:
    HOME.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, indent=2))
    path.chmod(stat.S_IRUSR | stat.S_IWUSR)  # 0600


def _id_token() -> str:
    """Return a fresh Cognito IdToken, refreshing from cache when possible."""
    if AUTH_CACHE.exists():
        cached = json.loads(AUTH_CACHE.read_text())
        try:
            auth = snoo_local.cognito_refresh(cached["refresh_token"])
            return auth["IdToken"]
        except snoo_local.SnooAuthError as exc:
            print(f"Cached session no longer valid ({exc}); run 'login' again.")
            sys.exit(1)
    print("No cached session. Run: python3 tools/snoo_cli.py login")
    sys.exit(1)


def cmd_login() -> None:
    email = input("SNOO account email: ").strip()
    password = getpass.getpass("SNOO password (hidden, used once, not saved): ")
    auth = snoo_local.cognito_login(email, password)
    _save_private(AUTH_CACHE, {"email": email, "refresh_token": auth["RefreshToken"]})
    print(f"Cached refresh token to {AUTH_CACHE} (0600).")

    devices = snoo_local.fetch_devices(auth["IdToken"])
    if not devices:
        print("No SNOO with a local token found on this account.")
        sys.exit(1)
    dev = devices[0]
    if len(devices) > 1:
        print(f"Multiple devices; using the first ({dev.name}).")
    # Default to the mDNS name (macOS resolves .local via Bonjour); override
    # with SNOO_IP=... if name resolution isn't available.
    host = os.environ.get("SNOO_IP") or dev.sni
    _save_private(
        DEVICE_CACHE,
        {
            "serial": dev.serial,
            "name": dev.name,
            "instance": dev.instance_name,
            "token": dev.local_token,
            "cert_fp": dev.cert_fp,
            "sni": dev.sni,
            "host": host,
        },
    )
    print(f"Saved device '{dev.name}' (serial {dev.serial}) -> {DEVICE_CACHE}")
    print(f"Local host {host}, SNI {dev.sni}. Try: python3 tools/snoo_cli.py state")


def _device() -> snoo_local.SnooLocalDevice:
    if not DEVICE_CACHE.exists():
        print("No cached device. Run: python3 tools/snoo_cli.py login")
        sys.exit(1)
    d = json.loads(DEVICE_CACHE.read_text())
    host = os.environ.get("SNOO_IP") or d.get("host") or d.get("sni") or DEFAULT_IP
    return snoo_local.SnooLocalDevice(
        host=host, token=d["token"], sni=d["sni"], cert_fp=d.get("cert_fp", "")
    )


def _print_state(d: dict) -> None:
    sm = d.get("state_machine", {})
    print(
        f"[{time.strftime('%H:%M:%S')}] state={sm.get('state')} "
        f"active={sm.get('is_active_session')} hold={sm.get('hold')} "
        f"audio={sm.get('audio')} white_noise={sm.get('sticky_white_noise')} "
        f"rssi={d.get('rx_signal', {}).get('rssi')}"
    )


def main(argv: list[str]) -> None:
    if not argv:
        print(__doc__)
        return
    cmd, rest = argv[0], argv[1:]
    if cmd == "login":
        cmd_login()
        return

    dev = _device()
    try:
        if cmd == "state":
            _print_state(dev.get_state())
        elif cmd == "monitor":
            print("Streaming state (Ctrl-C to stop)\n")
            for state in dev.stream_state():
                _print_state(state)
        elif cmd == "start":
            print(dev.start())
        elif cmd == "stop":
            print(dev.stop())
        elif cmd == "weaning":
            print(dev.weaning_baseline())
        elif cmd == "level":
            if not rest:
                print("usage: level <0-4|baseline>")
                return
            print(dev.set_level(rest[0]))
        elif cmd == "whitenoise":
            print(dev.set_white_noise((rest[0] if rest else "on") == "on"))
        else:
            print(f"unknown command: {cmd}\n")
            print(__doc__)
    except snoo_local.SnooLocalError as exc:
        print(f"ERROR: {exc}")
        sys.exit(1)


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except KeyboardInterrupt:
        print()
