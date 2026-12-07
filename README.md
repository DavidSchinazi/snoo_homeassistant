# SNOO Smart Sleeper — local Home Assistant integration

A Home Assistant custom integration that controls a [SNOO Smart
Sleeper](https://www.happiestbaby.com/products/snoo-smart-bassinet) **locally**,
over your LAN, via the bassinet's undocumented on-device HTTPS API — instead of
round-tripping every command through Happiest Baby's cloud.

The cloud is contacted only at startup — to authenticate (the same sign-in the
built-in SNOO integration does) and read each device's local token. After that,
state streaming and every command (start/stop, soothing level, sticky white
noise, …) go straight to the device on port 8443; no address or cloud token is
stored between restarts.

> Status: **first cut of the HA integration.** The vendored local client
> ([`custom_components/snoo_local/snoo_local.py`](custom_components/snoo_local/snoo_local.py))
> is complete and proven against a real SNOO. The Home Assistant layer — an
> account-based config flow (one entry per Happiest Baby account, mirroring the
> built-in integration's hub model; a SNOO found on the LAN via mDNS opens that
> same account login), a push update coordinator, and entity
> platforms — is implemented, imports cleanly against Home Assistant 2026.12.0,
> and passes a unit suite (client SSE/command parsing, cloud-response parsing,
> and entity logic). Setup needs no IP address: the device is found and
> re-resolved over mDNS. It has **not yet been loaded end-to-end in a running
> Home Assistant**; that's the next step. Goal:
> eventually upstream local support to
> [`python-snoo`](https://github.com/sanghviharshit/python-snoo) and the
> [official Home Assistant SNOO integration](https://www.home-assistant.io/integrations/snoo/).

## How it works

| Layer | When | What |
|-------|------|------|
| **Cloud** (Amazon Cognito + Happiest Baby API) | At each startup | Authenticate (same as the built-in integration) and read the account's devices to grab each SNOO's `localConnection` token + certificate fingerprint. |
| **Local** (device HTTPS on `:8443`) | Every read/command | `GET /state` is a Server-Sent-Events stream; `POST /command` runs the device's local command allowlist. The device cert is pinned by fingerprint. The device's address is resolved from its mDNS name at runtime (no static IP is stored), so a DHCP lease change heals itself. |

The local client is **dependency-free** (Python standard library only), so the
integration needs no `pip install` step — which is what makes the
symlink + `git pull` + restart deployment below work on a Dockerised Home
Assistant.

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

Because everything the integration imports lives under
`custom_components/snoo_local/` (the client is vendored), the symlink is all
Home Assistant needs — there are no extra packages to install in the container.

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
  __init__.py       setup/unload of a config entry
  config_flow.py    account sign-in (stores username/password) + reauth + zeroconf
  coordinator.py    per-device push coordinator (background SSE reader thread)
  discovery.py      resolve a device's LAN address from its mDNS name
  entity.py         shared base entity (device info, command helper)
  sensor.py         status + Wi-Fi signal
  switch.py         session on/off, sticky white noise
  select.py         soothing level
  const.py          domain + config keys + level maps
  manifest.json     HA integration metadata
  snoo_local.py     vendored, dependency-free SNOO client (cloud auth + local API)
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
