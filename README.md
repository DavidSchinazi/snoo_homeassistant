# SNOO Smart Sleeper — local Home Assistant integration

A Home Assistant custom integration that controls a [SNOO Smart
Sleeper](https://www.happiestbaby.com/products/snoo-smart-bassinet) **locally**,
over your LAN, via the bassinet's undocumented on-device HTTPS API — instead of
round-tripping every command through Happiest Baby's cloud.

The cloud is contacted exactly **once**, at setup, to mint a long-lived local
token. After that, state streaming and every command (start/stop, soothing
level, sticky white noise, …) go straight to the device on port 8443.

> Status: **foundation.** The vendored local client
> ([`custom_components/snoo_local/snoo_local.py`](custom_components/snoo_local/snoo_local.py))
> is complete and proven against a real SNOO. The Home Assistant wiring
> (config flow, update coordinator, entity platforms) is being built on top of
> it. Goal: eventually upstream local support to
> [`python-snoo`](https://github.com/sanghviharshit/python-snoo) and the
> [official Home Assistant SNOO integration](https://www.home-assistant.io/integrations/snoo/).

## How it works

| Layer | When | What |
|-------|------|------|
| **Cloud** (Amazon Cognito + Happiest Baby API) | Once, at setup | Log in, read the account's devices, grab each SNOO's `localConnection` token + certificate fingerprint. |
| **Local** (device HTTPS on `:8443`) | Every read/command | `GET /state` is a Server-Sent-Events stream; `POST /command` runs the device's local command allowlist. The device cert is pinned by fingerprint. |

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

The device IP defaults to `192.168.2.10`; override with `SNOO_IP=…`. Cached
credentials live in `~/.snoo_ha/` (outside the repo, `0600`), never in git.

## Coexistence with the built-in SNOO integration

This integration's domain is **`snoo_local`**, not `snoo`, on purpose. A custom
component named `snoo` would *shadow* Home Assistant's built-in SNOO integration
for the entire instance and take over its config entries. Using `snoo_local`
means it runs **alongside** the core `snoo` integration without touching it, and
it only ever controls the specific device(s) you add to it — so a production
SNOO managed by the core integration is never affected while you develop.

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

## Repository layout

```
custom_components/snoo_local/
  __init__.py       integration entry point
  const.py          domain + config keys
  manifest.json     HA integration metadata
  snoo_local.py     vendored, dependency-free SNOO client (cloud auth + local API)
tools/
  snoo_cli.py       developer CLI for testing the client from a dev machine
```
