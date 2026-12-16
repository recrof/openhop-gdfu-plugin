# GDFU Updater: an openHop Repeater plugin

Flash nRF52 nodes that run the [GDFU bootloader](https://github.com/jbrazio/gdfu) over GFSK, using
the repeater's own SX1262. It is the same transfer as the GDFU desktop and phone apps (GDFU v1: START →
SET_TX_POWER → init packet → 192-byte DATA frames → FINISH), driven from the repeater dashboard.

> **GDFU mode takes the repeater off the mesh.** The SX1262 cannot do LoRa and GFSK at the same time.
> While GDFU mode is on, the repeater does not receive or repeat anything. The plugin only takes the
> radio when you press **Enter GDFU mode**, and gives it back when you press **Exit**, after an idle
> timeout, after a hard session limit, or when the plugin stops.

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

`takeover` in the config chooses how:

| Value     | What happens                                                                                                                                                    |
|-----------|-----------------------------------------------------------------------------------------------------------------------------------------------------------------|
| `auto`    | Use lease protocol 2 when available; restart fallback only when the lease endpoint returns 404.                                                                                                     |
| `restart` | Works on stock openHop. Saves the repeater's `radio_type`, sets it to `none`, restarts the repeater, waits for `radio_status: disabled`, then opens the chip. On exit: closes the chip, puts the old `radio_type` back, restarts, and waits for `ok`. |
| `lease`   | Needs version 2 of the proposed `/api/radio_lease` endpoints (see [docs/radio-lease-proposal.md](docs/radio-lease-proposal.md)). No restarts; the repeater gets the radio back on its own if the plugin stops renewing. |

For lease mode, discovery returns only the required hardware fields, without exporting the
repeater configuration. A lost renewal cancels work and closes the chip. Return is complete only
when Repeater confirms `idle` and `radio_status: ok`; otherwise the saved recovery state remains.
An expired lease fences the managed plugin before reopening the radio. Older lease implementations
must be upgraded together with this plugin; they do not trigger a restart fallback.

Safety nets for the restart hand-off:

- The hand-off state is written to `$OPENHOP_PLUGIN_DATA/takeover.json` (mode 0600) **before** each
  step. If the plugin or the whole box restarts half-way, the plugin finds it at start-up and puts the
  repeater's radio back (or finishes an entry younger than 5 minutes).
- It uses a short-lived API token it creates for itself and revokes afterwards, so the hand-back does
  not depend on your browser session.
- Idle timeout (no open GDFU page; default 10 min) and maximum session length (default 60 min) return
  the radio even if you forget. A running transfer is never cut by either limit; they apply once it ends.
- On SIGTERM (plugin stop, update, uninstall) the radio goes back before the process exits.

Expect the dashboard to be unreachable for a few seconds twice per session (once on entry, once on exit)
with the restart hand-off.

## Install

Download the wheel from the [latest release](https://github.com/recrof/openhop-gdfu-plugin/releases/latest)
and install it from the dashboard's **Plugins** page (upload), or with the API:

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" \
  -F "wheel=@openhop_gdfu_plugin-0.1.3-py3-none-any.whl" \
  http://127.0.0.1:8000/api/plugins/install
```

To build the wheel yourself:

```bash
pip wheel --no-deps -w dist .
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
| `takeover`             | `auto`                  | `auto`, `restart` or `lease`.                                                                 |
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

Tested on a real repeater (SX1262 on the Pi header) flashing a RAK4631 over GFSK with the restart hand-off, plus
unit tests against a simulated radio and a fake repeater API. Not yet tested: the CH341 adapter, Docker installs,
and the lease hand-off, whose repeater side is proposed in
[openhop-dev/openhop_repeater#658](https://github.com/openhop-dev/openhop_repeater/pull/658).
Try it first on a node you can reach with a cable.

## License

MIT, see [LICENSE](LICENSE). `tests/gdfu-test-vectors.json` comes from the
[gdfu-bootloader](https://github.com/jbrazio/gdfu-bootloader) project (MIT).
