# Electrolux AC — Home Assistant integration

Control Electrolux (and Electrolux-brand, e.g. Frigidaire) air conditioners in
Home Assistant through the official Electrolux Group Developer API, with
real-time updates over SSE.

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
- **Air direction (beta, optional account login)**: fixed vane position 1–6 or
  swing wide/up/middle/down, like the ONE app. See *Electrolux account login*.
- Real-time push via the Electrolux livestream (SSE) with a 5-minute
  reconciliation poll.

## Requirements

An Electrolux developer API key and JWT tokens. Get them at
[developer.electrolux.one](https://developer.electrolux.one):

1. Sign in with your Electrolux app account.
2. Create an API key on the dashboard.
3. Generate an access token + refresh token.

## Installation (HACS)

1. In HACS → Integrations → three-dot menu → **Custom repositories**.
2. Add `https://github.com/lbkeppler/eletrolux-ac` with category **Integration**.
3. Install **Electrolux AC**, then restart Home Assistant.
4. Settings → Devices & Services → **Add Integration** → **Electrolux AC**.
5. Paste your API key, access token, and refresh token.

## Electrolux account login (optional, beta)

On some appliances (e.g. YI09F) the Developer API cannot move the vane:
`flapPosition` is declared a number but the appliance only takes it as text,
so every write fails (500 / 406 "Type mismatch"). The ONE app uses a different
backend, logged in with your Electrolux account, and sends
`{"flapOscillate": "OFF"}` then `{"flapPosition": "4"}`.

In **Settings → Devices & services → Electrolux AC → Configure**, enter the
e-mail and password of your Electrolux app account (and the 2-letter country).
The integration then:

- exposes **Air direction** (`select.*_air_direction`) and makes
  **Flap position** writable, both sent through the app backend;
- retries a command through the app backend when the Developer API fails
  with a 5xx;
- includes the app backend's view of each appliance in *Download diagnostics*.

The password is stored in Home Assistant's config entry (like any integration
login). This backend is not a public API and may change without notice. Leave
the e-mail empty to turn it off.

## Notes

- Free tier limits: 10 req/s, 5000 req/day, one SSE channel. The integration
  uses a single SSE connection plus a 5-minute poll, well within the quota.
- Tokens are stored in Home Assistant and refreshed automatically (shortly
  before they expire); you are only asked to re-authenticate when the API
  actually rejects the refresh token, never because of a temporary 5xx.
- Refresh tokens are **single use** and the free tier allows **one SSE
  channel**: do not share the same tokens/API key with another integration
  or script, or the livestream will keep being closed right after it opens.
- If the appliance stops reporting to the cloud (state frozen even in the
  official app), the **Cloud sync** sensor turns on and a Repairs warning
  appears: power-cycle the air conditioner (breaker/plug, ~1 minute).
- Transient API errors (500/502/503/504/429, timeouts) are retried
  automatically, and the server's answer is included in the log line.

## Changelog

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
