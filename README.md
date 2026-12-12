# SNOO Smart Sleeper — local Home Assistant integration

A Home Assistant custom integration that controls a [SNOO Smart
Sleeper](https://www.happiestbaby.com/products/snoo-smart-bassinet) **locally**,
over your LAN, via the bassinet's undocumented on-device HTTPS API — instead of
round-tripping every command through Happiest Baby's cloud.

The cloud is contacted at startup — to authenticate and read each device's
local token — and again only to refresh that token: ahead of its expiry, and
when a local command fails. State streaming and every command (start/stop,
soothing level, sticky white noise, …) go straight to the device on port 8443;
no address or cloud token is stored between restarts.

If a SNOO can't be reached on the LAN, that device falls back to being driven
through the Happiest Baby cloud instead, so the integration keeps working while
the device is offline locally. This is decided at setup and again while
running: a device that drops off the LAN moves to the cloud after a few failed
reconnects, and a device on the cloud is retried on the LAN every five minutes
and moves back once it answers. The logs say, per device, which channel is in
use.

> Status: **early, under active development.** The vendored local client
> ([`custom_components/snoo_local/snoo_local.py`](custom_components/snoo_local/snoo_local.py))
> is proven against a real SNOO. The Home Assistant layer is built directly on
> Home Assistant core's `snoo` integration: the entity platforms are taken
> verbatim and the local features are layered on in the coordinator and setup,
> so a future upstream contribution stays small. It is an account-based config
> flow (one entry per Happiest Baby account; a SNOO found on the LAN via mDNS
> opens that same account login) with per-device push coordinators that use the
> LAN when a device is reachable and fall back to the cloud when it isn't. It
> imports cleanly against Home Assistant 2026.12.0 and passes a unit suite
> (client SSE/command parsing, cloud-response parsing, on-device `/state`
> parsing into the shared data type, the local and cloud command adapters, the
> token-refresh retry, the refresh schedule, and switching channels at
> runtime). Setup needs
> no IP address: the device is found and re-resolved over mDNS. The local path
> runs in a live Home Assistant against a real SNOO, and the cloud fallback (at
> setup, and switching both ways while running) has been exercised end-to-end
> against it. Goal: eventually upstream local support to
> [`python-snoo`](https://github.com/Lash-L/python-snoo) and the
> [official Home Assistant SNOO integration](https://www.home-assistant.io/integrations/snoo/).

## Documentation

- [`docs/philosophy.md`](docs/philosophy.md) — why the integration is built the
  way it is (minimal divergence from core; the goal of a small upstream PR).
- [`docs/reverse-engineering.md`](docs/reverse-engineering.md) — how the local
  API was worked out, and what each cloud/device endpoint returns.
- [`docs/roadmap.md`](docs/roadmap.md) — remaining work.

## How it works

| Layer | When | What |
|-------|------|------|
| **Cloud** (Amazon Cognito + Happiest Baby API) | At each startup; then to refresh the local token | Authenticate against the Happiest Baby account and read the account's devices to grab each SNOO's `localConnection` token + public-key pin (`certFp`). The token is re-read after half of its remaining validity (`tokenExpiry`; at most hourly) and whenever a LAN command fails, in which case the command is retried once with it. It is also re-read before a device gives up on the LAN, and when a LAN probe finds the device but gets no state; if it changed, the LAN is tried once more with it. |
| **Local** (device HTTPS on `:8443`) | Every read/command, when reachable | `GET /state` is a Server-Sent-Events stream; `POST /command` runs the device's local command allowlist. Before the local token is sent, the device's TLS public key is checked against the cloud's `certFp` (a SHA-256 of the key, not of the whole cert), so the token never reaches an impostor on the LAN. The device's address is resolved from its mDNS name at runtime (no static IP is stored), so a DHCP lease change heals itself. |
| **Cloud fallback** (`python-snoo`) | A device not reachable on the LAN | Live state and commands go through the Happiest Baby cloud via [`python-snoo`](https://github.com/Lash-L/python-snoo) — an MQTT-over-WebSocket subscription for state, published commands over the same connection. |

**Keeping updates flowing.** A channel can stop delivering without raising an
error, and for a SNOO that is the failure that matters most, so each one is
checked on a timer:

- **Cloud sign-in.** The integration refreshes the Cognito tokens itself,
  shortly before they expire, instead of relying on `python-snoo`'s timer (which
  stops for good after a single failed refresh). A failed refresh is retried
  with backoff (30 s up to every 5 min, forever); a refused refresh token
  triggers a fresh sign-in with the stored password. A device list the cloud
  refuses (401/403) refreshes the sign-in and is tried once more.
- **LAN.** Every minute the state is read on a connection of its own and
  compared with what the `/state` stream delivered (ignoring countdowns). A
  failed read, or a change the stream never delivered, restarts the stream; a
  device that is really gone then fails its reconnects and moves to the cloud.
- **Cloud.** Every minute the MQTT connection is checked (locally, no traffic)
  and reopened if it closed; every 15 minutes the device is asked for its
  status, and the connection is reopened if no answer comes within 60 s. It is
  also reopened after every token refresh, with the new token. While updates
  are unconfirmed the device is asked every minute instead, so a recovery
  shows quickly.
- **Availability.** A stream error, failed poll, closed connection or
  unanswered status request starts a 2-minute grace period; any state that
  arrives cancels it. If none does, the device's entities are marked
  **unavailable** until the next state arrives. Blips and a LAN-to-cloud switch
  (under a minute) never show. Recovery is automatic either way. Add
  `not_from: unavailable` to state triggers that shouldn't fire again when the
  entities come back.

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
so it runs anywhere (including on the Pi's Python). Among other things it checks
the public-key pin against throwaway certificates made with openssl: the hash
matches openssl's, a re-issued cert with the same key still passes, and a wrong
pin or a malformed cert is refused:

```bash
python3 -m pytest tests/test_client.py
```

`tests/test_coordinator.py` imports Home Assistant and `python-snoo`, so it
needs Home Assistant installed (ideally the version your Pi runs); it checks
that the device's `/state` payload parses into the shared `SnooData` the entity
platforms read, that the local and cloud command adapters map each command
correctly and log failures, that a failed local command retries once with a
re-fetched token, and the token-refresh schedule.
The full suite has been run against **Home Assistant 2026.12.0** on Python 3.14.
While the
`pytest-homeassistant-custom-component` harness hasn't caught up to that HA
version, disable its (incompatible) plugin autoload when running everything:

```bash
PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python3 -m pytest
```

## Troubleshooting & debug logging

Home Assistant shows a failed command only as e.g. "Starting Start failed"; the
cause is in the log. The channel each device uses, failures, token-refresh
retries and the cloud fallback log at WARNING, so they show up with the default
logger. For everything else — every LAN request and response, and each token
refresh — raise the integration's loggers in `configuration.yaml`:

```yaml
logger:
  logs:
    custom_components.snoo_local: debug
    python_snoo: debug     # the cloud channel
```

What to look for:

- **A rejected LAN command** logs the device's full raw reply, headers and body.
- **Tokens are never logged**, only fingerprints such as
  `...a1b2 (sha256:3f9c07de, len 80)`: the last four characters, a SHA-256
  prefix and the length. That is enough to tell whether a token changed.
- **A failed LAN command is retried once** after re-fetching the local token.
  The retry logs the old and new token fingerprints and whether the token
  `changed` or stayed `UNCHANGED`, then `retry succeeded` or `retry failed too`.
  An `UNCHANGED` success means the first failure was transient, not the token.
- **The device's TLS public key** is logged once per client at INFO as
  `local TLS public key … (matches the cloud pin)`. A mismatch logs at WARNING
  with both values (`does not match the cloud pin …; refusing to send the
  token`), and the command or state stream fails with `SnooLocalPinError`.
- **The channel each device uses** is logged at WARNING whenever it is
  chosen. At setup that's `connected over the LAN (local channel)`, `not
  reachable on the LAN (…); falling back to the cloud channel`, or `has no
  local credentials from the cloud; using the cloud channel`. While running,
  switches log in both directions: `lost the LAN
  channel (N reconnects failed, last error: …); switching to the cloud
  channel`, and later `reachable on the LAN again …; switched back to the local
  channel`. Each failed LAN reconnect, and each LAN probe while on the cloud,
  logs at DEBUG. If the token re-read before switching brings a new token,
  `got a new local token from the cloud; trying the LAN again with it` logs at
  INFO.
- **The scheduled token refresh** logs `next local token refresh in … h` and,
  when it runs, the old and new tokens with their expiries.
- **The health checks** log at WARNING when they act: `LAN state poll failed
  (…); restarting the state stream`, `LAN state stream missed an update (stream
  has …, device reports …); restarting the stream`, and `reconnecting the cloud
  channel: …` with the reason. When the grace period runs out: `no updates
  confirmed for 120 s (last problem: …); marking its entities unavailable`, and
  on recovery `updates are flowing again after … s`. A failed cloud sign-in refresh logs `cloud token
  refresh failed (attempt N): …; retrying in … s`; a successful one logs at
  INFO.

## Repository layout

```
custom_components/snoo_local/
  __init__.py       setup/unload of a config entry; LAN-or-cloud per device
  config_flow.py    account sign-in (stores username/password) + reauth + zeroconf
  coordinator.py    push coordinator: LAN SSE reader thread or cloud; local/cloud command
                    adapters (failure logging, retry); scheduled local-token refresh;
                    health checks that reconnect a channel that stops delivering
  cloud_auth.py     keeps the cloud sign-in fresh (replaces python-snoo's refresh timer)
  discovery.py      resolve a device's LAN address from its mDNS name
  snoo_local.py     vendored, dependency-free local SNOO client (cloud auth + local API)
  baby_settings.py  read and save the settings stored on the cloud's baby record
  const.py          domain
  manifest.json     HA integration metadata
  strings.json, translations/en.json   UI text
  icons.json, quality_scale.yaml        taken from core (icons.json adds the settings entities)
  entity.py, sensor.py, binary_sensor.py, switch.py, select.py, button.py, event.py
                    entity platforms — taken from Home Assistant core's snoo integration
                    (event.py adds the "restart" event type core is missing; entity.py,
                    select.py and switch.py add the settings entities below the core code)
tools/
  snoo_cli.py       developer CLI for testing the client from a dev machine
```

## Entities

These are Home Assistant core's `snoo` entities, unchanged — driven over the LAN
or the cloud transparently:

| Entity | Platform | What it does |
|--------|----------|--------------|
| State | sensor | Current state-machine state (baseline, level 1–4, stopped, …) |
| Time left | sensor | When the current session's timer expires (diagnostic) |
| Intensity | select | Baseline / Level 1–4 |
| Level lock | switch | Hold the current soothing level |
| Sleepytime sounds | switch | Sticky white noise on/off |
| Start | button | Start a soothing session |
| Left / Right safety clip | binary_sensor | Whether each swaddle clip is fastened (diagnostic) |
| Snoo event | event | Device events (cry, activity press, timer, …) |

Three more control settings that are stored in the Happiest Baby cloud rather
than on the bassinet, so they always go through the cloud (the SNOO's local API
has no command for them). A change applies to a running SNOO within seconds.
The SNOO doesn't report them, so they are re-read every 5 minutes, and at once
after the SNOO reports a config change. They are the settings the app offers
without a subscription; the others are not saved for an account without one.

| Entity | Platform | What it does |
|--------|----------|--------------|
| Starting Level Volume | select | White-noise volume at the starting level: No Sound / Lowest / Low / Normal / High / Highest |
| Soothing Volume | select | Volume at the soothing levels: No Sound / Normal / High / Highest |
| Motion Limiter | switch | The app's Motion Limiter setting, on/off |
