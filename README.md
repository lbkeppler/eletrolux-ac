# Electrolux AC — Home Assistant integration

Control Electrolux (and Electrolux-brand, e.g. Frigidaire) air conditioners in
Home Assistant through the same backend the Electrolux ONE app uses, logged in
with your app account, with real-time updates over its WebSocket.

> Not affiliated with, developed, or supported by Electrolux.

## Features

- `climate` entity: on/off, modes (cool/auto/dry/fan-only), target temperature,
  fan speed, vertical swing — all driven by what your unit reports as supported.
- Turning on works like the IR remote: one command carries ON plus the mode,
  target temperature, fan speed and swing shown in Home Assistant, so the AC
  starts exactly as displayed instead of resuming whatever it last stored.
- Sensors: ambient temperature, filter state, Wi-Fi signal.
- Switches: sleep mode, clean air, panel lock, scheduler, display light.
- Connectivity binary sensor.
- **Air direction**: fixed vane position 1–6 or swing wide/up/middle/down,
  like the ONE app.
- Real-time push over the app's WebSocket, with a 5-minute reconciliation
  poll (one request returns every appliance with its state).

## Requirements

The e-mail and password of your Electrolux ONE app account, and its country
(2-letter code, e.g. `BR`). No developer API key or tokens.

## Installation (HACS)

1. In HACS → Integrations → three-dot menu → **Custom repositories**.
2. Add `https://github.com/lbkeppler/eletrolux-ac` with category **Integration**.
3. Install **Electrolux AC**, then restart Home Assistant.
4. Settings → Devices & Services → **Add Integration** → **Electrolux AC**.
5. Enter the app account e-mail, password and country.

## Why the app backend (since 0.3.0)

Up to 0.2 the integration used the public Electrolux Group Developer API. It
kept failing: sporadic 500/502/504 and gateway timeouts, a flaky `/info`, a
livestream that dropped right after connecting, single-use refresh tokens that
forced a manual re-authentication, and no way to move the vane on some
appliances (the YI09F only takes `flapPosition` as text). Everything now goes
through the ONE app backend instead.

The password is stored in Home Assistant's config entry (like any integration
login), so an expired session just means a new login; you are only asked
again if Electrolux rejects the password. This backend is not a public API and
may change without notice.

### Upgrading from 0.2.x

The entry is migrated automatically: if the *Electrolux account login* was
filled in the options, it becomes the login and nothing else is needed.
Otherwise a **Re-authenticate** notice appears — enter the app e-mail and
password there. The developer API key and tokens are discarded. Entity ids do
not change.

## Notes

- If the appliance stops reporting to the cloud (state frozen even in the
  official app), the **Cloud sync** sensor turns on and a Repairs warning
  appears: power-cycle the air conditioner (breaker/plug, ~1 minute).
- Transient backend errors (500/502/503/504/429, timeouts) are retried
  automatically; a command the appliance rejects shows an error right away.

## Changelog

### 0.3.0
- **Everything goes through the Electrolux ONE app backend** (account
  e-mail/password). The Developer API, its API key/tokens and the SSE
  livestream are gone.
- Live updates over the app's WebSocket; the poll is a single request for all
  appliances.
- Existing entries migrate automatically (the app login from the options is
  reused; otherwise Home Assistant asks for it once).
- Login problems open a re-authentication flow; a rejected password is the
  only thing that asks you again.

### 0.2.0b2 (beta)
- Fix: re-authenticating with new tokens failed with "Unknown error"
  (`_abort_if_unique_id_mismatch` needs `reason=` as a keyword).

### 0.2.0b1 (beta)
- Optional Electrolux account login (options flow) for the ONE app backend.
- New *Air direction* select (fixed 1–6, swing wide/up/middle/down); *Flap
  position* writes go through the app backend with the value as text.
- Developer API 5xx on a command → one retry through the app backend.
- Diagnostics download, with the app backend's state for comparison.

### 0.1.4
- Detects when the Electrolux cloud stops receiving updates from the
  appliance — a known appliance/cloud fault where the AC still obeys
  commands but its reported state (in Home Assistant *and* the official app)
  freezes until it is power-cycled:
  - new diagnostic **Cloud sync** problem sensor and a **Repairs** warning
    telling you to power-cycle the AC; both clear by themselves once the
    appliance reports again;
  - a command the cloud drops as "already in desired state" because of the
    frozen value now shows a clear error instead of silently doing nothing;
  - the thermostat keeps the value you sent instead of snapping back to the
    frozen one after every poll.

### 0.1.3
- Climate: translated fan speeds (Auto/Low/Medium/High/Turbo) and swing
  states in English and Portuguese, with matching icons — Turbo no longer
  shows as a blank icon in the thermostat card.

### 0.1.2
- Livestream: request `text/event-stream` (the stream was being closed right
  after opening), resync state on every reconnect, log the real cause of each
  drop (once, not thousands of times) and stop + ask for reauth when the
  credentials are dead instead of retrying forever.
- API: retry sporadic 500/502/503/504/429 and timeouts on every call
  (state and commands too), honor `Retry-After`, refresh the access token
  proactively, and no longer open a reauth flow on a 5xx/timeout from the
  token endpoint.
- Polling: one failing appliance keeps its last-known state instead of making
  all entities unavailable; a failed command triggers a resync.
- Climate: implement the `native_*` temperature API required from HA 2026.11
  (the old properties stop working in 2027.11); older cores still supported.

### 0.1.1
- displayLight as a switch, stopTime in hours, skip phantom controls.
