# SNOO Smart Sleeper — local Home Assistant integration

A Home Assistant custom integration that controls a [SNOO Smart
Sleeper](https://www.happiestbaby.com/products/snoo-smart-bassinet) **locally**,
over your LAN, via the bassinet's undocumented on-device HTTPS API — instead of
round-tripping every command through Happiest Baby's cloud.

The cloud is contacted at startup — to authenticate and read each device's
local token. After that, state streaming and every command (start/stop,
soothing level, sticky white noise, …) go straight to the device on port 8443;
no address or cloud token is stored between restarts.

If a SNOO can't be reached on the LAN, that device falls back to being driven
through the Happiest Baby cloud instead, so the integration keeps working while
the device is offline locally. The logs say, per device, which channel is in
use.

> Status: **early, under active development.** The vendored local client
> ([`custom_components/snoo_local/snoo_local.py`](custom_components/snoo_local/snoo_local.py))
> is proven against a real SNOO. The Home Assistant layer — an account-based
> config flow (one entry per Happiest Baby account; a SNOO found on the LAN via
> mDNS opens that same account login), per-device push coordinators that use the
> LAN when a device is reachable and fall back to the cloud when it isn't, and
> entity platforms — is implemented, imports cleanly against Home Assistant
> 2026.12.0, and passes a unit suite (client SSE/command parsing, cloud-response
> parsing, cloud-state normalization, and entity logic). Setup needs no IP
> address: the device is found and re-resolved over mDNS. The local path has
> been loaded in a running Home Assistant; the **cloud fallback is new and not
> yet exercised end-to-end**. Goal: eventually upstream local support to
> [`python-snoo`](https://github.com/Lash-L/python-snoo) and the
> [official Home Assistant SNOO integration](https://www.home-assistant.io/integrations/snoo/).

## How it works

| Layer | When | What |
|-------|------|------|
| **Cloud** (Amazon Cognito + Happiest Baby API) | At each startup | Authenticate (same as the built-in integration) and read the account's devices to grab each SNOO's `localConnection` token + certificate fingerprint. |
| **Local** (device HTTPS on `:8443`) | Every read/command, when reachable | `GET /state` is a Server-Sent-Events stream; `POST /command` runs the device's local command allowlist. The device cert's fingerprint is logged alongside the cloud's recorded fingerprint for debugging but is not pinned — the cloud record can go stale (e.g. after the SNOO is re-provisioned), and the local token is what authenticates the session. The device's address is resolved from its mDNS name at runtime (no static IP is stored), so a DHCP lease change heals itself. |
| **Cloud fallback** (`python-snoo`) | A device not reachable on the LAN | Live state and commands go through the Happiest Baby cloud via [`python-snoo`](https://github.com/Lash-L/python-snoo) — an MQTT-over-WebSocket subscription for state, published commands over the same connection. |

The local path is **dependency-free** (Python standard library only). The cloud
fallback uses `python-snoo`, declared as a requirement; Home Assistant installs
it automatically on first setup, and if you already run the official Snoo
integration it is already present. The symlink + `git pull` + restart
deployment below still works on a Dockerised Home Assistant — only that one
package is fetched, and only when a cloud fallback is first needed.

## Try it from your Mac (no Home Assistant needed)

```bash
python3 tools/snoo_cli.py login      # one-time cloud login (caches a refresh token, not your password)
python3 tools/snoo_cli.py state      # one snapshot
python3 tools/snoo_cli.py monitor    # live stream
python3 tools/snoo_cli.py start
python3 tools/snoo_cli.py level 2
python3 tools/snoo_cli.py stop
```

The device address defaults to its mDNS name (e.g. `Snoo_3286.local`, which
macOS resolves via Bonjour); override with `SNOO_IP=…` (an IP or hostname).
Cached credentials live in `~/.snoo_ha/` (outside the repo, `0600`), never in
git.

## Coexistence with the built-in SNOO integration

This integration's domain is **`snoo_local`**, not `snoo`, on purpose. A custom
component named `snoo` would *shadow* Home Assistant's built-in SNOO integration
for the entire instance and take over its config entries. Using `snoo_local`
means it runs **alongside** the core `snoo` integration without touching it.

Like the built-in integration, this one is account-scoped: an entry owns exactly
the SNOOs on the Happiest Baby account you sign in with. Keeping a production
SNOO on a **different account** therefore guarantees this integration can't see
or control it while you develop against a test unit.

## Install on Home Assistant (Raspberry Pi, Docker)

This mirrors the clone-and-symlink layout used for `hatch_rest_homeassistant`,
so updates are just `git pull` + restart.

1. On the Pi, from the **root of the data volume** shared with the HA container
   (the directory that contains HA's `custom_components/`):

   ```bash
   git clone https://github.com/DavidSchinazi/snoo_homeassistant.git
   ln -s ../snoo_homeassistant/custom_components/snoo_local custom_components/snoo_local
   ```

2. Restart Home Assistant.

To update later:

```bash
cd <data-volume-root>/snoo_homeassistant && git pull
# then restart Home Assistant
```

The local path lives entirely under `custom_components/snoo_local/` (the client
is vendored), so for LAN-only use the symlink is all Home Assistant needs. The
one declared requirement, `python-snoo`, is pulled in only for the cloud
fallback; Home Assistant installs it automatically, and it is already present if
you run the official Snoo integration.

## Development & tests

`tests/test_client.py` is **standard-library only** — no Home Assistant needed —
so it runs anywhere (including on the Pi's Python):

```bash
python3 -m pytest tests/test_client.py
```

`tests/test_entities.py` imports the HA entity base classes, so it needs Home
Assistant installed (ideally the version your Pi runs). The full suite has been
run against **Home Assistant 2026.12.0** on Python 3.14. While the
`pytest-homeassistant-custom-component` harness hasn't caught up to that HA
version, disable its (incompatible) plugin autoload when running everything:

```bash
PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python3 -m pytest
```

## Repository layout

```
custom_components/snoo_local/
  __init__.py       setup/unload of a config entry; LAN-or-cloud per device
  config_flow.py    account sign-in (stores username/password) + reauth + zeroconf
  coordinator.py    base + local push coordinator (background SSE reader thread)
  cloud.py          cloud fallback coordinator (python-snoo, MQTT push)
  discovery.py      resolve a device's LAN address from its mDNS name
  entity.py         shared base entity (device info, state access)
  sensor.py         status + Wi-Fi signal
  switch.py         session on/off, sticky white noise
  select.py         soothing level
  const.py          domain + config keys + level maps
  manifest.json     HA integration metadata
  snoo_local.py     vendored, dependency-free local SNOO client (cloud auth + local API)
  strings.json, translations/en.json   UI text
tools/
  snoo_cli.py       developer CLI for testing the client from a dev machine
```

## Entities

| Entity | Platform | What it does |
|--------|----------|--------------|
| Session | switch | Start / stop a soothing session |
| White noise | switch | Sticky white noise on/off |
| Soothing level | select | Baseline / Level 1–4 (also starts motion) |
| Status | sensor | Current state-machine state |
| Signal strength | sensor | Wi-Fi RSSI (diagnostic, disabled by default) |
