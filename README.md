# GDFU Updater: an openHop Repeater plugin

Flash nRF52 nodes that run the [GDFU bootloader](https://github.com/jbrazio/gdfu) over GFSK, using
the repeater's own SX1262. It is the same transfer as the GDFU desktop and phone apps (GDFU v1: START →
SET_TX_POWER → init packet → 192-byte DATA frames → FINISH), driven from the repeater dashboard.

> **GDFU mode takes the repeater off the mesh.** The SX1262 cannot do LoRa and GFSK at the same time.
> While GDFU mode is on, the repeater does not receive or repeat anything. The plugin only takes the
> radio when you press **Enter GDFU mode**, and gives it back when you press **Exit**, after an idle
> timeout, after the session limit, or when the plugin stops.

## What it does

- **Radio card**: shows which radio the repeater has and how it will be handed over; pick the GDFU
  profile (1 = 433.175 MHz, 2 = 864.1 MHz, default; 3 = 915 MHz) and the TX power (10–22 dBm,
  used by both ends).
- **Targets**: GDFU bootloaders heard on the current profile (beacons), with board, RSSI/SNR and age.
- **Firmware library**: upload Nordic DFU `.zip` packages (the ones MeshCore publishes for OTA). They are
  checked (manifest, init packet, CRC16, device type, size) and kept on the repeater.
- **Flash**: one transfer at a time, with progress, cancel (sends ABORT), and a log.

The UI reuses the repeater dashboard's own stylesheet (it loads the dashboard's CSS bundle at
run time) and theme, so cards, buttons, inputs and dialogs look like the rest of openHop.

## Supported hardware

- `radio_type: sx1262` (SPI on the Pi header) and `sx1262_ch341` (USB CH341 adapter).
- Not supported: KISS/serial modems, multi-radio set-ups, other chips. The plugin refuses to start GDFU
  mode on those and leaves the repeater alone.

## How the radio is handed over

**GDFU requires radio lease protocol 2** ([Repeater PR #660](https://github.com/openhop-dev/openhop_repeater/pull/660)).
If the API is missing, the protocol is older, or the host cannot lend the radio, GDFU mode is
unavailable. The plugin does not export or change the repeater configuration or restart services.

- Repeater suspends mesh operation and lends the chip to this managed plugin. The plugin renews
  the 120-second lease every 30 seconds. A lost renewal cancels work and closes the chip.
- Exit returns the radio. The idle timeout (10 minutes by default) and session limit (60 minutes)
  apply after any running transfer finishes. **Cancel transfer** leaves GDFU mode active so you
  can try again. Use **Exit GDFU mode** to resume repeating.
- On shutdown, the plugin closes the radio before acknowledging release. If entry is still
  blocked or the lease expires, Repeater must confirm the process has stopped before reopening
  the chip. Recovery can take until lease expiry. The next discovery checks for `idle` and a
  healthy radio before another session can start.

### Credentials and recovery

The plugin creates a temporary Repeater API token for the lease so returning the radio does not
require an open dashboard. `$OPENHOP_PLUGIN_DATA/takeover.json` (mode `0600`) can contain this
credential. Do not share it. A failed token deletion keeps a cleanup record for retry, including
after the plugin starts again. Cleanup does not repeat a confirmed radio handback. If the delete
reply was lost, open the dashboard so the plugin can check the token list with a fresh login.
If the plugin cannot reach Repeater during shutdown and will stay disabled, check Repeater's
API tokens and revoke any leftover **GDFU Updater** token for the ended session manually.

**Upgrading from a restart-based version:** exit GDFU mode and verify the repeater is back on
the mesh first. The old `takeover` setting is ignored, including `restart`. An unfinished legacy
handover blocks entry. Use the previous version to finish recovery, or verify the original radio
configuration and revoke the old token before moving the stale journal aside with the plugin stopped.

See the [radio lease contract](docs/radio-lease-proposal.md) for details.

## Install

Use a wheel built from this branch or a [release](https://github.com/recrof/openhop-gdfu-plugin/releases)
that requires protocol 2. Upload it from the dashboard's **Plugins** page or use the API
(substitute your wheel filename):

```bash
WHEEL=dist/your-plugin.whl
curl -X POST -H "Authorization: Bearer $TOKEN" \
  -F "wheel=@${WHEEL}" \
  http://127.0.0.1:8000/api/plugins/install
```

To build the wheel yourself:

```bash
python3 -m pip wheel --no-deps -w dist .
```

Enable it (`POST /api/plugins/enable` with `{"id":"gdfu.updater"}`) and open
`/plugins/gdfu.updater/` from the dashboard.

The plugin's venv pulls `openhop_core[hardware]>=1.1.4` (Linux only) for the SX1262 driver.

## Configuration

`$OPENHOP_PLUGIN_DATA/config.json` (defaults in `openhop-plugin.json`):

| Key                    | Default                 | Meaning                                                                                       |
|------------------------|-------------------------|-----------------------------------------------------------------------------------------------|
| `api_port`             | `8020`                  | Port of the plugin's own HTTP API (the dashboard page talks to it).                           |
| `api_bind`             | `0.0.0.0`               | Bind address. Use `127.0.0.1` behind a reverse proxy.                                         |
| `public_api_url`       | `""`                    | Full URL of the API as browsers should reach it, e.g. when the dashboard is behind HTTPS.     |
| `repeater_url`         | `http://127.0.0.1:8000` | Where the repeater API is.                                                                    |
| `idle_timeout_minutes` | `10`                    | Return the radio after this long with no GDFU page open (minimum 1).                          |
| `max_session_minutes`  | `60`                    | Return the radio after this long; a running transfer finishes first (minimum 5).             |
| `default_profile`      | `2`                     | GDFU profile used when GDFU mode starts.                                                      |
| `default_tx_power`     | `10`                    | TX power in dBm (10–22).                                                                      |
| `simulate`             | `false`                 | Never touch the radio or the repeater; a simulated target answers. For trying the UI.         |
| `allowed_origins`      | `[]`                    | Extra browser origins allowed to call the API (same host is always allowed).                  |

An optional `sx1262.gdfu_max_tx_dbm` in the repeater's own config caps GDFU's TX power.

### Network and auth

openHop plugins cannot add routes to the repeater's web server, so the plugin runs its own small API on
`api_port`. The page finds it via the plugin runtime info. Open that port on the firewall for the
dashboard's clients, or set `public_api_url` to a reverse-proxied path. If the dashboard is served
over HTTPS, the API must be too (browsers block mixed content); the page says so if it happens.

Every API call carries the dashboard login (JWT); the plugin checks it against the repeater before
doing anything, and only answers browsers from the same host (plus `allowed_origins`).

## Check your frequency and power

GDFU uses 80 kbit/s GFSK with about 187 kHz of bandwidth. Make sure the profile frequency and the TX power
are allowed where the repeater is. The 864.1 MHz profile is marked "not yet validated" upstream.

## Development

```bash
python3 -m pytest tests
```

```bash
OPENHOP_PLUGIN_DATA=/tmp/gdfu-dev OPENHOP_GDFU_DEV_NO_AUTH=1 PYTHONPATH=src python3 -m openhop_gdfu
```

`OPENHOP_GDFU_DEV_NO_AUTH` only works when `api_bind` is a loopback address. Put
`{"simulate": true, "api_bind": "127.0.0.1"}` in the data dir's `config.json`.
`tools/dev_preview.py <dashboard-build-dir>` serves a built dashboard plus this UI on port 8765.

## Status

The earlier restart-based implementation was tested on a Pi-header SX1262 with a RAK4631.
The lease path has automated coverage with simulated hardware. This does not verify a physical
GFSK transfer or CH341 support on your installation.
Try it first on a node you can reach with a cable.

## License

MIT, see [LICENSE](LICENSE). `tests/gdfu-test-vectors.json` comes from the
[gdfu-bootloader](https://github.com/jbrazio/gdfu-bootloader) project (MIT).
