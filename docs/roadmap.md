# Roadmap

What's left to do. See [philosophy](philosophy.md)
for the rules any of this must respect.

## Status (2026-12-07)

The core-based rebuild is done, deployed to the Pi, and verified: the LAN
channel connects to the debug SNOO and its entities match core's model. What
remains is mostly verification, lifecycle edge cases, and the upstreaming path.

## TODO

### Upstreaming path (the whole point)
Goal: contribute local support to the official integration.
- **python-snoo** ([Lash-L](https://github.com/Lash-L/python-snoo)) — the local
  `/state` + `/command` client (currently vendored in `snoo_local.py`) likely
  belongs here, behind the same interface the cloud client exposes, so core can
  adopt it transparently.
- **HA core `snoo`** — once python-snoo speaks local, the coordinator's
  LAN-first / cloud-fallback logic is the actual PR. Keep divergence minimal so
  that PR stays small.
- python-snoo 0.8.3 has no per-device unsubscribe, so the coordinator reaches
  into `Snoo._mqtt_callbacks` / `_mqtt_tasks` to stop one device's cloud
  subscription. A `stop_subscribe(device)` belongs in python-snoo.
- **HA core `snoo` bug:** `event.py` leaves `"restart"` out of `event_types`, so
  a SNOO's restart event raises `ValueError`. Fixed here; send the one-line fix
  upstream on its own.
- **Open:** decide the split between the two PRs and the interface python-snoo
  should expose for local control.
