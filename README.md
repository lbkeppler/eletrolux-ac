# Electrolux AC — Home Assistant integration

Control Electrolux (and Electrolux-brand, e.g. Frigidaire) air conditioners in
Home Assistant through the official Electrolux Group Developer API, with
real-time updates over SSE.

> Not affiliated with, developed, or supported by Electrolux.

## Features

- `climate` entity: on/off, modes (cool/auto/dry/fan-only), target temperature,
  fan speed, vertical swing — all driven by what your unit reports as supported.
- Sensors: ambient temperature, filter state, Wi-Fi signal.
- Switches: sleep mode, clean air, panel lock, scheduler, display light.
- Connectivity binary sensor.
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

## Notes

- Free tier limits: 10 req/s, 5000 req/day, one SSE channel. The integration
  uses a single SSE connection plus a 5-minute poll, well within the quota.
- Tokens are stored in Home Assistant and refreshed automatically (shortly
  before they expire); you are only asked to re-authenticate when the API
  actually rejects the refresh token, never because of a temporary 5xx.
- Refresh tokens are **single use** and the free tier allows **one SSE
  channel**: do not share the same tokens/API key with another integration
  or script, or the livestream will keep being closed right after it opens.
- Transient API errors (500/502/503/504/429, timeouts) are retried
  automatically, and the server's answer is included in the log line.

## Changelog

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
