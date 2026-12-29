# Proposal: a radio lease for openHop plugins

Status: the GDFU Updater requires protocol 2 from
[openHop Repeater #660](https://github.com/openhop-dev/openhop_repeater/pull/660).
Discovery fails closed on hosts without that API.

## Why

Some plugins need the repeater's own LoRa chip for a short time in a mode the mesh cannot share:
GFSK firmware updates (this plugin), spectrum sweeps, CW/test transmissions, link tests at
other settings. Plugins run out of process. Before leases, a plugin could temporarily
set `radio_type: none`, restart the whole repeater, use the radio, then put the old type back and
restart again. This approach:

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
For a standalone radio, read `radio_type` and `hardware` here. If `requires_radio_id` is true,
`radio_type: fabric` describes the stack, not a driver. Use `radios` from the running stack;
there is no idle hardware block to open. The dashboard shows the literal `radio_id`, `radio_type`,
`frequency_hz` and `is_default`. Unsupported entries show `reason`. A modem must have
`gfsk_tx_allowed: true`; `gfsk_rx_capable` and `gfsk_tx_capable` may be unknown (`null`) but
not explicitly false. Recheck under the temporary API key before requesting the lease.

### Selecting a fabric endpoint

Example: `POST /api/radio_lease/acquire` for a modem named `bench`:

```json
{"holder":"gdfu.updater","protocol_version":2,"ttl_s":120,"confirm_mesh_suspend":true,"radio_id":"bench","pause_all":false,"gfsk_tx":true}
```

`radio_id` and the boolean `pause_all` are acquisition-only fields for a fabric. Never fall back
to the default. Selective suspension is the default; endpoints keep their existing routes. Packets
for the reserved endpoint are not rerouted. The entire mesh here means this repeater's mesh RX
delivery and TX, not receiver power. A one-member fabric still needs the ID and returns an effective
`pause_all: true`. Verify the ID, effective scope, selected driver, returned hardware and modem TX
grant on acquire and renew. Return any inconsistent grant without opening hardware. For an endpoint
change, release first. Use only the owner-bound `lease_id` for subsequent calls.

Omit `gfsk_tx` on native radios. A multi-radio CH341 endpoint requires a dedicated bridge and
explicit selector. Close only its own bridge after chip cleanup and before acknowledging closure.

### Standalone `POST /api/radio_lease/acquire`

```json
{ "holder": "gdfu.updater", "ttl_s": 120, "confirm_mesh_suspend": true, "protocol_version": 2 }
```

1. Refuse with 409 if a lease is held, a CAD calibration or spectrum sweep is running, or the radio
   is unsupported. The following steps describe native `sx1262` and `sx1262_ch341` handover.
   For USB and TCP modems, see the extension below.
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
radio handles, then acknowledges closure. Repeater returns the endpoint to normal mesh operation.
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
- **Visibility**: check `radio_id` and `pause_all` for the actual scope. Aggregate `radio_status`
  can remain `ok` during a selective lease; it is not proof of return without `state: idle`.
- **Re-open delay**: after `cleanup()`, wait a moment before the reply so the kernel has really released
  `/dev/spidev*` and the GPIO lines (`gpiod` line requests).

## Where it fits in the code

- `repeater/web/radio_lease.py`: a `RadioLeaseEngine` next to `spectrum_sweep_engine.py` and
  `cad_calibration_engine.py`, using the same `daemon_instance` / `event_loop` handles.
- `repeater/web/api_endpoints.py`: CherryPy handlers for lease and packet calls.
- `repeater/radio_selection.py` and `repeater/radio_handover.py`: select and reserve the running
  endpoint, lend native hardware or broker modem I/O, then return the endpoint to the fabric.
- Tests: acquire/renew/release, expiry, refusal while a sweep runs, refusal without the
  confirmation flag, restart while leased.

## What the GDFU plugin does with it

`takeover.py` calls `acquire` with `ttl_s: 120` when GDFU mode starts, `renew` every 30 s while the
mode is on, and `release` when it leaves (Exit button, idle timeout, max session length, SIGTERM).
On native radios it opens the chip from the returned `hardware` block, so it never needs `config_export`.

### USB and TCP modem packet extension

For `modem_usb` and `modem_tcp`, idle protocol 2 discovery uses `hardware.gfsk_rx`
with default preset 3 at 915000000 Hz. Optional `hardware.gfsk_presets` (per modem
row in a fabric) lists host-supported `{preset, frequency_hz}` pairs, not a firmware
capability guarantee. Valid pairs: 1/433175000, 2/864100000 and 3/915000000.
Request the selected integer `gfsk_preset` only on acquire. Without the list, omit
that field and permit only 3. Require the exact selected pair in `hardware.gfsk_rx`
on the grant, renewal and owner status before busy retries. Never substitute another
profile. The plugin requires
`gfsk_tx_allowed: true`. Permission is not capability: the plugin requests `gfsk_tx: true` on
acquire and verifies that the same managed holder receives that explicit grant. An RX-only or
inconsistent grant is returned without sending anything. Repeater keeps the existing USB serial handle or TCP socket.

`modem.py` uses the same temporary API key for the entire lease. POST `gfsk_rx` continuously
while listening and waiting for replies, including idle polls: the outer renewal does not keep
the modem timer alive. POST `gfsk_tx` once per send with an opaque hex packet and a monotonically
increasing tag (1–65535 across jobs). The engine serializes packet access. It accepts a matching
tag and status 0 as local completion only, then checks the GDFU reply from the RX queue. A normal
remote ACK timeout can repeat a confirmed send with a **new** local tag.

On modem leases, use the plugin’s `default_tx_power` (integer 10–22 dBm) for the target.
Validate it before START and send SET_TX_POWER after the START ACK. The job reports the
request, not measured output. No per-flash or local modem power override.

For image DATA only, a successful `gfsk_tx` envelope with the exact integer tag, integer
`status` 3 (`ERR_RADIO_BUSY`) or 14 (`ERR_CHANNEL_BUSY`), and `rearm_us: null` means the
modem refused this request before transmission. Core consumes the tag even on immediate
refusal. The plugin waits 100/200/400 ms using the cancellation event, checks the owner’s
live grant with `GET /api/radio_lease` before each retry, and submits the same encoded frame
under a fresh tag. The three-retry budget spans both codes and all ACK attempts for that
frame. It does not extend the lease, the target session timeout or the GDFU session limit.
Core pacing and the host’s final writer checks still apply.

The job exposes `modem_busy_retries` separately from `resends` (RF) and `lost_frames`
(distinct image frames needing RF resends). `last_modem_busy` holds the latest refusal,
not packet bytes or credentials. The wire offset includes the init packet; `image_offset`
starts at zero for the first image chunk. Init DATA at wire offset zero is never eligible.
Target NACKs, including `NACK_BUSY`, are not modem refusals. Neither HTTP 409 nor HTTP 503
is proof of a rejected transmission. An uncertain result, lost grant, invalid confirmation,
radio fault, exhausted budget or cancellation ends modem I/O without sending ABORT.

Stop packet I/O before `release` with `radio_closed: true`. Reconcile an uncertain release with
owner status and radio health. Revoke the temporary key only after a healthy return. On process
restart, return a pending modem lease instead of resuming it with a reset tag counter.
