# Design philosophy

The one rule that explains every structural choice: **diverge from Home
Assistant core's `snoo` integration as little as possible**, so local support
can eventually be contributed upstream as a small, reviewable PR.

An earlier version of this integration hand-wrote its own entities. It worked,
but its device info and entity names didn't match core's, which made it both
confusing to run next to core and expensive to upstream. It was rebuilt
(2026-12-07) directly on top of core's source.

## What that means in practice

### Entity platforms are verbatim core — do not touch them

These files are copied **byte-for-byte** from
`homeassistant/components/snoo/` and must stay that way:

```
entity.py  sensor.py  binary_sensor.py  switch.py  select.py  button.py  event.py
icons.json  quality_scale.yaml
```

One exception, a core bug fix waiting to go upstream: `event.py` adds
`"restart"` to the event types. python-snoo reports a rebooting SNOO as a
`restart` event, which core's list leaves out (its translations already have
it), so the entity raised `ValueError` instead of recording it.

A second exception, a new feature meant for its own upstream PR: the cloud
settings entities (Starting Level Volume, Soothing Volume, Motion Limiter).
They are added at the end of `entity.py`, `select.py`, `switch.py` and
`icons.json` in core's style, on their own `SnooSettingsCoordinator`, and
leave the core code above them untouched. Their cloud calls live in
`baby_settings.py`, which belongs in python-snoo's `Baby` class upstream.

If a local feature seems to need an entity change, that's a signal to push the
change upstream into core instead, or to absorb it in the transport layer below.

### All local behaviour lives in the transport layer

Only these files differ from core, and they hold 100% of the local logic:

- `snoo_local.py` — vendored, **stdlib-only** client for the device's on-device
  HTTPS API (cloud auth to mint the token + the local `/state`/`/command`).
- `discovery.py` — resolve the device's LAN address from its mDNS name.
- `cloud_auth.py` — keeps the cloud sign-in fresh. python-snoo 0.8.3 stops
  refreshing for good after one failed refresh; the fix belongs upstream.
- `coordinator.py` — core's `SnooCoordinator`, extended to stream the LAN
  `/state`, to swap in a local command object, and to keep the local token
  fresh (scheduled refresh, plus a retry when a command fails), and to check
  each channel on a timer and reconnect one that stops delivering.
- `__init__.py` — core's setup, plus a best-effort fetch of each device's
  `localConnection` token.
- `config_flow.py` — core's flow, plus a `zeroconf` discovery step.

### The command-adapter seam (why entities never change)

Core's entities issue every command as
`self.coordinator.snoo.<method>(device, …)`. The coordinator exploits this:

- **Cloud device** → `coordinator.snoo` is a thin `SnooCloudCommands` wrapper
  that forwards to the real `python_snoo.snoo.Snoo` and logs failures.
- **Local device** → `coordinator.snoo` is a `SnooLocalCommands` adapter with the
  *same method signatures*, running the vendored LAN client in the executor; a
  failed command re-fetches the local token and is retried once.

Core's entities wrap any command error in a generic "… failed" message and drop
the cause, so the adapters are also where failures get logged — another reason
the entity files never need to change.

Both are interchangeable, so the entity files don't know or care which channel
is in use. Likewise, the coordinator's data is always a
`python_snoo.containers.SnooData` — the LAN `/state` payload parses straight into
it — so the entities read one shape either way.

### Local first, cloud fallback

Each device is driven over the LAN when reachable (mDNS → on-device `/state`
SSE + `/command`), and falls back to the Happiest Baby cloud via `python-snoo`
when it isn't — matching core's behaviour so the integration keeps working while
a device is offline locally. The choice is revisited while running (repeated
LAN reconnect failures move a device to the cloud; a periodic LAN probe moves it
back). The channel in use is logged per device at WARNING, whenever it is chosen
(at setup and on every switch), so it is visible with the default logger. See [cert note](reverse-engineering.md) for how
the device's public key is pinned.

This adds a real dependency — `python-snoo==0.8.3` in the manifest — so the
"no pip install" property now holds only for the *local* path.

### Coexist, don't shadow: domain is `snoo_local`

The domain is **`snoo_local`**, not `snoo`. A custom component named `snoo` would
shadow core's built-in integration for the whole instance and seize its config
entries. `snoo_local` runs **alongside** core untouched. Like core, it is
account-scoped (one config entry per Happiest Baby account), so pointing it at a
**test account** guarantees it can't see or control a production SNOO on a
different account.

### Translations are inlined

`translations/en.json` must contain **inlined English**, because custom
components don't resolve `[%key:…%]` references at runtime (core resolves them at
build time, which custom components have no equivalent of). `strings.json` keeps
the `[%key:…%]` references, as the upstream source would.

### Don't name the other integration in shipped text

Per the maintainer's preference, UI strings and source comments don't refer to
"the built-in/official SNOO integration." (Docs like this one, which exist to
explain the upstreaming goal, do.)

## The litmus test for any change

Before editing, ask: *would this change survive as part of a PR to core's `snoo`
integration?* If the answer is "no, it's custom-component plumbing," it belongs
in the transport layer. If "yes," write it the way core would accept it.
