# Roadmap & open questions

What's left to do, and the decisions still open. See [philosophy](philosophy.md)
for the rules any of this must respect.

## Status (2026-12-07)

The core-based rebuild is done, deployed to the Pi, and verified: the LAN
channel connects to the debug SNOO and its entities match core's model. What
remains is mostly verification, lifecycle edge cases, and the upstreaming path.

## TODO

### Cloud fallback
- **Verified at setup (2026-12-07).** With an `iptables` REJECT on the Pi for
  the debug SNOO's `:8443` only (mDNS still resolving), a config-entry reload
  logged `not reachable on the LAN ([Errno 111] Connection refused); falling
  back to the cloud channel` at WARNING, then `using the cloud channel`.
  `set_sticky_white_noise` on/off went out as cloud commands and the switch
  state came back over MQTT in ~0.3 s each. Removing the rule and reloading
  brought the LAN channel back (public key matched the pin).
- **Done and verified live (2026-12-07): switching channels while running.**
  The test above showed the fallback was setup-only. Now:
  - LAN → cloud: after `LAN_FAILURES_BEFORE_CLOUD` (3) consecutive stream
    attempts with no state event, the reader thread stops and the device
    moves to the cloud (WARNING `lost the LAN channel …`). A stream that
    answers but sends no state (e.g. a rejected token) counts as failed.
  - The `/state` stream now uses TCP keepalive (~60 s), since an idle SNOO
    sends no heartbeat and a silently vanished device otherwise left the
    stream waiting forever. Reconnecting on idle was rejected because every
    reconnect yields a `status_requested` state, which the event entity
    would fire as a new event.
  - Cloud → LAN: every `LAN_PROBE_INTERVAL` (5 min) on the cloud, resolve
    and `GET /state`; on success the device's cloud MQTT subscription is
    stopped and the LAN reader restarted (WARNING `reachable on the LAN
    again …`). The local token refresh now runs on either channel.
  - python-snoo 0.8.3 has no per-device unsubscribe, so the coordinator
    pops the device from `Snoo._mqtt_callbacks` / `_mqtt_tasks` and cancels
    the task. A `stop_subscribe(device)` belongs in python-snoo as part of
    upstreaming.
- Live run on the debug SNOO, LAN channel up and idle:
  - `iptables -I INPUT -s <snoo> -p tcp --sport 8443 -j DROP` (replies
    dropped, so it looks like a vanished device): the stream failed 61 s
    after its last traffic (keepalive 30 + 3×10 s), the three reconnects
    timed out 15 s apart, and the device was on the cloud 92 s after the
    block. Cloud commands worked.
  - Unblocked: the next probe, 5 min after the switch, moved it back to the
    LAN, and commands went to `/command` again.
  - A DROP on the Pi's own OUTPUT chain instead took ~2 min to fail the
    stream: Linux treats a locally dropped keepalive probe as local
    congestion and keeps retrying it. That comes from the test method, not
    the code; test with INPUT.
  - The dead stream fails with `[Errno 32] Broken pipe` from the TLS layer,
    not `ETIMEDOUT`.
- **Not seen live:** that the device's cloud MQTT subscription really closes
  on the switch back. python-snoo logs through the root logger, which the
  Pi filters. A unit test covers it.

### Handle local-token expiry
`localConnection.tokenExpiry` is a unix epoch (seconds) — the local token is
long-lived but finite. One seen on 2026-12-07 expired at exactly midnight UTC
(`1796774400`); the cloud gives no issue time, so the real lifetime is unknown.
- **Done:** the coordinator re-fetches the token from the cloud after half of
  its *remaining* validity (at most hourly; every 12 h with no usable expiry),
  and a failed LAN command re-fetches it and retries once. Both log the old and
  new token fingerprints and expiries, and whether the token changed.
- **Open:** learn the cloud's actual rotation pattern from those logs, and
  decide whether a token that keeps failing should trigger reauth or the cloud
  fallback rather than hourly re-fetches.

### Upstreaming path (the whole point)
Goal: contribute local support to the official integration.
- **python-snoo** ([Lash-L](https://github.com/Lash-L/python-snoo)) — the local
  `/state` + `/command` client (currently vendored in `snoo_local.py`) likely
  belongs here, behind the same interface the cloud client exposes, so core can
  adopt it transparently.
- **HA core `snoo`** — once python-snoo speaks local, the coordinator's
  LAN-first / cloud-fallback logic is the actual PR. Keep divergence minimal so
  that PR stays small.
- **Open:** decide the split between the two PRs and the interface python-snoo
  should expose for local control.

### Full `hass`-boot tests
`tests/test_coordinator.py` tests state parsing + the command adapter without
booting HA; `tests/test_client.py` is stdlib-only. There's **no** full config-
entry/entity test because `pytest-homeassistant-custom-component` has no release
for HA 2026.12.0 yet.
- Add proper setup/flow tests once that harness catches up.

## Open questions / not yet decided

### Cosmetic: the `_3` entity-id suffix
The live entities are `…harrison_s_snoo_3_*` because the old hand-written
entities held the base slugs (now deleted). Freeing the slugs doesn't auto-rename
existing entities.
- Decided for now: **leave them** — renaming or remove-and-re-add changes entity
  IDs that the user's automations reference. Revisit only if asked.

### Certificate pinning
- Decided: **pin the device's public key** against the cloud `certFp`. That
  field is a SHA-256 of the key (SPKI), not of the whole cert. The earlier
  "staleness" was us hashing the wrong thing (see
  [reverse-engineering](reverse-engineering.md)).
- **Open:** if the device ever generates a new key (factory reset?), the pin
  fails until the cloud record catches up. A failed command re-fetches `certFp`
  along with the token, but nobody has watched this happen yet.

### Channel visibility in logs
Local success logs at **INFO**, cloud fallback at **WARNING**. On a box whose
logger is at WARNING (the Pi), a healthy local connection is invisible.
Command failures, retries, failed token refreshes and public-key pin
mismatches log at WARNING. The README's troubleshooting section documents
raising the loggers.
- **Open:** is "normal = INFO, degraded = WARNING" the right split, or should the
  active channel always be visible?

### Manifest `loggers`
`manifest.json` has `"loggers": ["snoo"]` (inherited from core), but this code
logs under `custom_components.snoo_local.*`.
- **Open:** confirm whether that key should list our logger namespace.

### Packaging / install
Install is clone + symlink + `git pull` + restart (see the README). No HACS.
- **Open:** add a `hacs.json` for one-click HACS install, or keep the symlink
  workflow? (The symlink workflow is what makes the dependency-free local path
  shine on a Dockerised HA.)

### Quality scale
`quality_scale.yaml` is core's (bronze). Upstreaming would need to satisfy the
scale's rules for the local additions too.
