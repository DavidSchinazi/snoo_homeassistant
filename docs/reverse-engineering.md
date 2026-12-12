# Reverse engineering the SNOO

How the local control in this integration was worked out, what each cloud and
device endpoint returns, and where the raw artifacts live. This is reference for
future work — the integration itself needs none of it at runtime; everything
learned here is already encoded in
[`custom_components/snoo_local/snoo_local.py`](../custom_components/snoo_local/snoo_local.py)
and [`tools/snoo_cli.py`](../tools/snoo_cli.py).

> **Secrets:** all tokens, fingerprints and emails below are redacted or fake.
> The real captures live in `~/snoo/` (gitignored, `chmod 600` on the auth
> cache) and must never be committed. Delete `~/snoo/` when done.

## The question

The SNOO app sends every command through Happiest Baby's cloud. We wanted to
drive the bassinet **locally** over the LAN. Two things had to be found: (1) is
there a local API, and (2) what authenticates to it.

## Tools we used

- **mitmproxy** against the SNOO phone app to capture its cloud + local traffic
  (`~/snoo/0.pcap`…`5.pcap`). This revealed the device talks HTTPS on
  `:8443` on the LAN, the mDNS service, and the cloud endpoints below.
- **Stdlib probe scripts** (no deps, so they run anywhere incl. the Pi). These
  are the working record of what was tried, in `~/snoo/`:
  - `snoo_local_token_test.py` — first hypothesis: does the Cognito token work
    on the local API? (It does **not** — see below.)
  - `snoo_probe.py` — the breakthrough: fetch all cloud responses, walk every
    string value, and try each as the local API's `X-Auth-Token` to discover
    which field is the local key.
  - `snoo_monitor.py` / `snoo_control.py` — read the local `/state` SSE stream
    and send local commands, once the token was known.
- **python-snoo** ([Lash-L/python-snoo](https://github.com/Lash-L/python-snoo))
  as a reference for the cloud/MQTT side.

## Layer 1 — Cloud (contacted only to mint the local token)

### Authentication: Amazon Cognito

The app's public Cognito client id is `6kqofhc8hm394ielqdkvli0oea`, pool region
`us-east-1`.

```
POST https://cognito-idp.us-east-1.amazonaws.com/
  x-amz-target: AWSCognitoIdentityProviderService.InitiateAuth
  content-type: application/x-amz-json-1.1

  {"AuthFlow":"USER_PASSWORD_AUTH","ClientId":"6kqofhc8hm394ielqdkvli0oea",
   "AuthParameters":{"USERNAME":"you@example.com","PASSWORD":"…"}}
```

Response (`AuthenticationResult`):

```json
{"AuthenticationResult":{
  "IdToken":"<JWT>", "AccessToken":"<JWT>", "RefreshToken":"<opaque>",
  "ExpiresIn":3600, "TokenType":"Bearer"}}
```

- Store the **RefreshToken** (a secret), never the password. Later runs swap it
  for a fresh `IdToken` with `AuthFlow: REFRESH_TOKEN_AUTH` /
  `AuthParameters: {"REFRESH_TOKEN": "<opaque>"}` (a refresh response does not
  echo the refresh token back — keep the old one).
- An account with MFA returns a `ChallengeName`; this simple flow can't complete
  that.
- The **`IdToken`** is the Bearer for the Happiest Baby API below. (`python-snoo`
  calls it `tokens.aws_id`; the integration reuses it, no second login.)

### Device list: where the local token comes from

```
GET https://api-us-east-1-prod.happiestbaby.com/hds/me/v11/devices
  authorization: Bearer <IdToken>
```

Response (one device, redacted):

```json
{"snoo":[{
  "serialNumber":"3286204726327812",
  "deviceType":1,
  "firmwareVersion":"v1.15.08",
  "babyIds":["<uuid>"],
  "name":"Harrison's SNOO",
  "presence":{"online":true,"since":"…"},
  "presenceIoT":{"online":true,"since":"…"},
  "awsIoT":{"thingName":"…","clientEndpoint":"…","awsRegion":"us-east-1","clientReady":true},
  "localConnection":{
     "token":"<LOCAL_TOKEN — the local API key>",
     "tokenExpiry":1799999999,
     "certFp":"<base64 SHA-256 of the device cert's public key (SPKI)>"
  },
  "lastSSID":{"name":"…","updatedAt":"…"},
  "provisionedAt":"…",
  "timezone":"…"
}]}
```

Key facts learned:

- **`localConnection.token`** is the local API key. It is a *different* token
  from the Cognito `IdToken`/`AccessToken` — those return `Invalid token format`
  on the local API. `snoo_probe.py` found this by brute-trying every string in
  every cloud response against local `/state`; only `localConnection.token`
  returned device state.
- **There is no `id` field.** The device's LAN name is derived from the first 4
  digits of `serialNumber` (see Layer 2).
- `localConnection.tokenExpiry` is a unix epoch in seconds — the local token is
  long-lived but not forever. One observed on 2026-12-07 was `1796774400`
  (exactly 2026-12-09 00:00 UTC, about a day and a half out) and stayed the same
  across several fetches that day. The response has no issue time, so the
  integration refreshes after half of the *remaining* validity (at most hourly).
- A `/state` request with a token the device rejects gets an error reply (like
  `Invalid token format`) with no `data:` events. The client doesn't check the
  status line on `/state`, so this ends as a stream with no state, which looks
  like any other failed attempt. That's why the integration re-reads the token
  once before moving a device to the cloud (and in the LAN probe, when the
  device answers with no state).
- **Observed rotation (debug SNOO, 2026-12-08/09).** The cloud hands out a new
  token once a day, in the afternoon UTC, a little before the old one expires.
  The new token expires at midnight UTC about a day later:

  | Last fetch with old token | First fetch with new token | Old expiry | New expiry |
  |---|---|---|---|
  | 2026-12-08 21:36 UTC | 2026-12-08 22:48 UTC | 2026-12-09 00:00 UTC | 2026-12-10 00:00 UTC |
  | 2026-12-09 20:51 UTC | 2026-12-09 22:25 UTC | 2026-12-10 00:00 UTC | 2026-12-11 00:00 UTC |

  So the rotation happens between about 21:36 and 22:25 UTC, with 1.5–2.5 h
  left on the old token, and each token is valid for roughly 26 h. The
  integration's halving schedule fetched the new token both times before the
  old one expired, with no failed commands.
- `localConnection.certFp` is a public-key pin: the base64 SHA-256 of the
  device cert's DER `SubjectPublicKeyInfo`, not of the whole cert (see the
  cert note below).

Other cloud endpoints seen (not needed by the integration):
`POST /us/me/v10/pubnub/authorize` (PubNub auth for the app's realtime), and
`GET /us/me/v10/babies` (baby profiles).

## Layer 2 — Local device API (every read/command)

### Discovery (mDNS)

- Service type `_snoo._tcp.local.`
- Instance name `Snoo_<first-4-of-serial>` — e.g. serial `3286…` →
  **`Snoo_3286`**, with a matching `id=3286` TXT record.
- TLS server name (SNI) / cert CN: **`Snoo_3286.local`**.
- Port **8443**, HTTPS.

The integration resolves the instance name to an IP at runtime, so no static IP
is stored and a DHCP change self-heals.

### TLS / the certificate finding

The device serves only a leaf cert: CN `Snoo_<id>.local`, issued by
`C=US, O=HBI, CN=HBI-CA`, with an ECDSA P-256 key. We don't have the HBI CA, so
we don't verify a chain. We **pin the public key** against the cloud's `certFp`
instead:

- `certFp` is the base64 SHA-256 of the cert's DER `SubjectPublicKeyInfo`. This
  is the OkHttp / HPKP pin format. It is *not* the SHA-256 of the whole cert.
- An earlier version hashed the whole cert. It got `6EJA2K7pAO1a…` where the
  cloud said `/QL9DK2zd112…`, rejected the real device, and pinning was turned
  off on the theory that the cloud record had gone stale. That theory was wrong.
  Hashing the same device's SPKI gives exactly `/QL9DK2zd112…` (checked
  2026-12-07).
- The device appears to re-issue its cert with new validity dates while keeping
  its key: the debug unit's cert had `notBefore` of that same day. A whole-cert
  hash would break on every re-issue. A key hash doesn't.
- The client checks the key on every connection, before it sends the
  `X-Auth-Token`. A mismatch raises `SnooLocalPinError`, so the token never goes
  to an impostor on the LAN. With no `certFp` the key is only logged. (The SSL
  context is a bare `SSLContext(PROTOCOL_TLS_CLIENT)` + `CERT_NONE`, deliberately
  not `ssl.create_default_context()`, which does a blocking `load_default_certs`
  that Home Assistant forbids on the event loop. The pin check replaces CA
  verification.)

### `GET /state` — Server-Sent-Events stream

```
GET /state HTTP/1.1
Host: Snoo_3286.local
X-Auth-Token: <LOCAL_TOKEN>
Accept: text/event-stream
Connection: keep-alive
```

Emits `data: {json}` events. A real snapshot (telemetry, not secret):

```json
{"event":"status_requested","event_time_ms":1796627872370,"iot_capable":true,
 "left_safety_clip":1,"right_safety_clip":1,"rx_signal":{"rssi":-47,"strength":95},
 "state_machine":{"audio":"on","down_transition":"NONE","hold":"off",
   "is_active_session":"false","prev_state":"BASELINE","session_id":"0",
   "since_session_start_ms":-1,"state":"ONLINE","sticky_white_noise":"off",
   "time_left":-1,"up_transition":"NONE","weaning":"off"},
 "sw_version":"v1.15.08","system_state":"normal"}
```

Quirks worth remembering:

- `state_machine.is_active_session` arrives as the **string** `"false"`, not a
  bool. (`python_snoo.containers.SnooData.from_dict` coerces it to bool `True`;
  harmless because no entity reads that field.)
- `state` values: `ONLINE` (= stopped/idle), `BASELINE`, `LEVEL1`…`LEVEL4`,
  `PRETIMEOUT`, `TIMEOUT`, `WEANING_BASELINE`, …
- The payload parses cleanly into `SnooData` — this is why the LAN channel can
  feed core's unmodified entities (see [philosophy](philosophy.md)).

### `POST /command` — local command allowlist

```
POST /command HTTP/1.1
Host: Snoo_3286.local
X-Auth-Token: <LOCAL_TOKEN>
Content-Type: application/json

{"command":"go_to_state","state":"LEVEL2","hold":"off"}
```

Commands confirmed to work locally:

| Intent | Body |
|--------|------|
| Start a session | `{"command":"start_snoo"}` |
| Stop / idle | `{"command":"go_to_state","state":"ONLINE"}` |
| Set level | `{"command":"go_to_state","state":"LEVEL1".."LEVEL4"\|"BASELINE"}` |
| Weaning baseline | `{"command":"go_to_state","state":"WEANING_BASELINE"}` |
| Level lock (hold) | add `"hold":"on"\|"off"` to `go_to_state` |
| Sticky white noise | `{"command":"set_sticky_white_noise","sticky_white_noise":"on"\|"off"}` |

Non-2xx responses carry a short text body (e.g. `Invalid token format`). The
integration logs the whole raw reply, headers included, when a command is
rejected.

The device enforces an explicit allowlist: any other command name gets
`403 {"status":"error","message":"Command not allowed over local HTTP"}`, so a
name's presence on the list can be probed without side effects. `send_status`
is allowed (it triggers a `status_requested` event). `go_to_state` does not
validate `state`: `"BOGUS"` returned 200 and nothing changed. Probed on
2026-12-11 (firmware v1.15.08) and **refused**: `set_weaning`,
`custom_get_history` (both in python-snoo's cloud command list), and every
guessed settings name — `set_config`, `update_config`, `config_change`,
`set_settings`, `update_settings`, `get_config`, `get_settings`,
`sync_settings`, `set_responsiveness[_level]`, `set_volume`,
`set_minimal_level_volume`, `set_soothing_level_volume`, `set_minimal_level`,
`set_motion_limiter`, `set_car_ride_mode`, `set_led_brightness`,
`set_brightness`, `set_audio`, `set_hold`.

## Baby settings (cloud only)

Responsiveness, volume, and the other app settings are stored on the **baby**
record, not the device: `GET /us/me/v10/babies/{babyId}` (the id is in the
device's `babyIds`) returns

```json
"settings": {"responsivenessLevel":"lvl0","minimalLevelVolume":"lvl-2",
  "soothingLevelVolume":"lvl0","minimalLevel":"baseline","motionLimiter":false,
  "weaning":false,"carRideMode":false,"daytimeStart":7,"ledBrightnessScale":3}
```

Without a subscription the app exposes only the two volumes and the motion
limiter; the rest need one.

- `PATCH /us/me/v10/babies/{babyId}` with a partial `{"settings": {...}}`
  **saves the free settings** (verified 2026-12-11 on the debug account,
  `minimalLevelVolume` and `motionLimiter`, then restored). It returns 200 with
  the whole baby record.
- Subscription settings are validated but **silently dropped** on an account
  without a subscription: `responsivenessLevel: "lvl+1"` returned 200 with the
  value unchanged.
- Allowed values, from the 400 validation messages:

  | Setting | Values |
  |---|---|
  | `minimalLevelVolume` (base-level volume) | `lvl-off`, `lvl-2`, `lvl-1`, `lvl0`, `lvl+1`, `lvl+2` |
  | `soothingLevelVolume` | `lvl-off`, `lvl0`, `lvl+1`, `lvl+2` |
  | `motionLimiter` | boolean |
  | `responsivenessLevel` (subscription) | `lvl-2`, `lvl-1`, `lvl0`, `lvl+1`, `lvl+2` |

- **The SNOO applies a change live, within seconds.** Listening test
  2026-12-11 on the debug SNOO: session locked at `BASELINE` (`hold: on`, so a
  cry couldn't change the level), `minimalLevelVolume` `lvl-2` → `lvl+2` by
  this PATCH alone, and the white noise got audibly louder. (A first try
  without the lock was confounded: a `cry` event moved it to `LEVEL1` eight
  seconds after the change.)
- The device reports nothing about it: the local `/state` stream emitted no
  `config_change` or any other event, and the state payload carries no volume
  or settings fields. Reading the current values means polling the baby
  record.
- `PUT` on it, `PATCH`/`GET` on `/settings` sub-paths, and `/us/me/v11`,
  `/hds/me/v11`, `/cs/me/v11` baby routes are all 404. `GET
  /hds/me/v10/devices/{serial}` is a real route (`1015 Device not found`), not
  explored further.

## Try it yourself

From a dev machine (the committed, maintained version of the probe scripts):

```bash
python3 tools/snoo_cli.py login     # one-time Cognito login; caches a refresh token (not the password)
python3 tools/snoo_cli.py state
python3 tools/snoo_cli.py monitor
python3 tools/snoo_cli.py level 2
python3 tools/snoo_cli.py stop
```

`SNOO_IP=` / `SNOO_SNI=` override discovery. Cached credentials live in
`~/.snoo_ha/` (outside the repo, `0600`).

## Artifact inventory (`~/snoo/`, gitignored)

| File | What |
|------|------|
| `0.pcap`…`5.pcap` | mitmproxy captures of the app's cloud + local traffic |
| `.snoo_auth.json` | cached `{email, refresh_token}` — **secret** |
| `devices.json`, `babies.json`, `pubnub_authorize.json` | saved cloud responses |
| `local_token_probe.json` | results of trying each cloud string as the local token |
| `snoo_probe.py` | cloud fetch + local-token brute-finder |
| `snoo_local_token_test.py` | first (failed) attempt using the Cognito token locally |
| `snoo_monitor.py`, `snoo_control.py`, `snoo_diag.py`, `snoo_local.py` | local stream/command scratch tools |
