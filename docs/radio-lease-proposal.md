# Proposal: a radio lease for openHop plugins

Status: protocol 2 contract for the matching, unreleased Repeater radio-lease changes.
The GDFU Updater plugin already speaks this API and uses it on its own when a repeater offers it
(`takeover: "auto"`); until then it falls back to the restart hand-off.

## Why

Some plugins need the repeater's own LoRa chip for a short time in a mode the mesh cannot share:
GFSK firmware updates (this plugin), spectrum sweeps, CW/test transmissions, link tests at
other settings. Plugins run out of process, so the only way they can get the chip today is to
set `radio_type: none`, restart the whole repeater, use the radio, then put the old type back and
restart again. That works, but it:

- takes the dashboard, MQTT, companion links and every other plugin down twice;
- loses the in-memory state (neighbour table, duplicate cache, counters) twice;
- leaves the repeater radio-less if the plugin dies at the wrong moment and nobody restores the config.

The unmerged spectrum-sweep branch (`Treehouse-00/pyMC_Repeater`, `feat/spectrum-sweep`) shows the
in-process half of the answer: hold the TX path, retune, do the work, restore, behind an explicit
`confirm_mesh_suspend`. A lease is the same idea made generic, with one more step: the repeater
**closes** the SPI/GPIO handles so another process can open them, and reopens them afterwards.

## API

All endpoints need the usual auth (JWT or `X-API-Key`). Bodies and replies use the existing
`{"success": …, "data": …}` envelope.

### `GET /api/radio_lease`

```json
{ "protocol_version": 2, "supported": true, "state": "idle", "holder": null, "expires_at": null, "radio_type": "sx1262" }
```

`state` is `idle`, `acquiring`, `leased`, `restoring` or `restore_failed`.
The same authenticated principal can recover its `lease_id` from status after a lost response.
Status also includes allowlisted `hardware` fields; full config export is unnecessary. A repeater without this endpoint answers 404, which is how
a plugin knows to fall back.

### `POST /api/radio_lease/acquire`

```json
{ "holder": "gdfu.updater", "ttl_s": 120, "confirm_mesh_suspend": true, "protocol_version": 2 }
```

1. Refuse with 409 if a lease is held, a CAD calibration or spectrum sweep is running, or the radio is
   a modem / multi-radio setup the repeater cannot hand over (`radio_type` other than `sx1262`
   / `sx1262_ch341` at first).
2. Refuse with 400 if `confirm_mesh_suspend` is not `true`.
3. Stop the dispatcher's TX queue and RX task, wait for an in-flight TX to finish (bounded, e.g. 5 s),
   put the chip to sleep and call `radio.cleanup()` so the SPI device, GPIO lines and CH341 handle are
   released. Mark `radio_status` as `"leased"` in `/api/stats`.
4. Reply with a lease id, the expiry and the hardware block the plugin needs to open the chip
   itself (the same keys as `sx1262` / `ch341` in `config.yaml`, nothing secret):

```json
{ "lease_id": "c0ffee…", "expires_at": 1765900000, "radio_type": "sx1262",
  "hardware": { "radio_type": "sx1262", "sx1262": { "bus_id": 0, "cs_id": 0, "reset_pin": 18, "…": "…" } } }
```

`ttl_s` is clamped to, say, 30–300 s.

### `POST /api/radio_lease/renew`

`{ "lease_id": "…", "ttl_s": 120 }` → new `expires_at`. 404 if gone, 409 if the monotonic TTL has already elapsed. Acquire, renew and release are bound to the same authenticated principal.

### `POST /api/radio_lease/release`

`{ "lease_id": "…", "radio_closed": true }`. The caller first cancels work and closes all
radio handles, then acknowledges closure. Repeater rebuilds its radio and restarts RX.
Only `state: idle` and `radio_status: ok` confirm return. A failed restore answers 503,
retains the lease and retries; an HTTP timeout answers 504 while the operation remains tracked.
Release with the same id can retry restoration. Missing closure acknowledgement is refused.

## Safety rules on the repeater side

- **Expiry**: confirm the managed borrower and its process group have stopped before reopening hardware.
  Failed stop or restore leaves `restore_failed` visible and retries safely.
- **Start-up**: a private checkpoint fences the previous borrower before radio initialization.
- **Plugin stop**: stop/disable/uninstall notifications trigger fenced restoration. A restart or
  update is not proof that a replacement process has closed its radio.
- **One at a time**: CAD calibration, spectrum sweep and a lease exclude each other.
- **Visibility**: `/api/stats` shows `radio_status: "leased"` and the holder, so the dashboard can show a
  banner ("Radio lent to gdfu.updater, mesh paused, back in 1:40").
- **Re-open delay**: after `cleanup()`, wait a moment before the reply so the kernel has really released
  `/dev/spidev*` and the GPIO lines (`gpiod` line requests).

## Where it fits in the code

- `repeater/web/radio_lease.py`: a `RadioLeaseEngine` next to `spectrum_sweep_engine.py` and
  `cad_calibration_engine.py`, using the same `daemon_instance` / `event_loop` handles.
- `repeater/web/api_endpoints.py`: four CherryPy handlers, plus the entries in `openapi.yaml`.
- The dispatcher / radio wrapper: a `suspend()` / `resume()` pair that stops the RX task, drains TX and
  calls `cleanup()`, then rebuilds the radio with the existing factory. That pair is the only real
  new mechanism; everything else is bookkeeping.
- Tests: acquire/renew/release, expiry, refusal while a sweep runs, refusal without the
  confirmation flag, restart while leased.

## What the GDFU plugin does with it

`takeover.py` calls `acquire` with `ttl_s: 120` when GDFU mode starts, `renew` every 30 s while the
mode is on, and `release` when it leaves (Exit button, idle timeout, max session length, SIGTERM).
It opens the chip from the returned `hardware` block, so it never needs `config_export` in that mode.
