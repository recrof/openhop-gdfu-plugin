# GDFU Updater: an openHop Repeater plugin

Flash nRF52 nodes that run the [GDFU bootloader](https://github.com/jbrazio/gdfu-bootloader) over GFSK, using
one of the repeater's radios. It is the same transfer as the GDFU desktop and phone apps (GDFU v1: START →
SET_TX_POWER → init packet → 192-byte DATA frames → FINISH), driven from the repeater dashboard.

> **The borrowed radio stops repeating.** A single radio cannot run LoRa and GFSK at once.
> On a multi-radio repeater the other radios stay active by default. The plugin only takes the
> radio when you press **Enter GDFU mode**, and gives it back when you press **Exit**, after an idle
> timeout, after the session limit, or when the plugin stops.

## Target requirements

The node you want to update must already have the **GDFU bootloader** for its board and radio
band. See the [supported boards and radio profiles](https://github.com/jbrazio/gdfu-bootloader#supported-hardware)
and [bootloader releases](https://github.com/jbrazio/gdfu-bootloader/releases). Entering GDFU mode
on the repeater only starts the listener. It does not install the bootloader or switch the target into it.

The target’s **current firmware must support GDFU OTA** to enter that bootloader remotely.
On MeshCore, `start ota` can start Bluetooth instead. If it does, the plugin won’t hear a GFSK
beacon. You may need USB access to install compatible firmware first.

The **new application firmware** must match the target board and work with its GDFU bootloader.
Choose a build with GDFU OTA support so you can start the next update remotely. A valid Nordic
DFU `.zip` and CRC do not prove board compatibility or GDFU OTA support.

## What it does

- **Radio card**: shows how the radio is handed over. For a directly attached SX1262, pick the GDFU
  profile (1 = 433.175 MHz, 2 = 864.1 MHz, default; 3 = 915 MHz) and the TX power (10–22 dBm,
  used by both ends).
- **Targets**: GDFU bootloaders heard on the current profile (beacons), with board, RSSI/SNR and age.
- **Firmware library**: upload Nordic DFU `.zip` packages for your target. They are
  checked (manifest, init packet, CRC16, device type, size) and kept on the repeater.
- **Flash**: one transfer at a time, with progress, cancellation and a log.

The UI reuses the repeater dashboard's own stylesheet (it loads the dashboard's CSS bundle at
run time) and theme, so cards, buttons, inputs and dialogs look like the rest of openHop.

## Supported hardware

- `radio_type: sx1262` (SPI on the Pi header) and `sx1262_ch341` (USB CH341 adapter).
- `modem_usb` and `modem_tcp`: experimental brokered GFSK on a duplex openHop Modem.
- KISS, disabled radios and modems known to lack duplex support cannot be used for flashing.

### Choosing a radio

Standalone radios work without a selector. On RF Fabric, pick a loaded endpoint by its exact ID.
The list shows driver, mesh frequency (when known), default route and unavailable reasons. An
unknown modem capability is checked when borrowing; it does not mean the modem supports TX.
A dedicated CH341 adapter needs an explicit serial number or USB bus and address on a multi-radio
host. A CH341 USB-to-SPI bridge is still a native SX1262, not a USB modem.

**Pause entire mesh** is off by default. Other endpoints keep their routes, so traffic for a
borrowed default radio or bridge link is not redirected or queued. Check the box to suspend all
mesh packet delivery and transmission on this repeater, not power off receivers. A one-member
fabric is selected automatically and always pauses the whole repeater. Exit before switching
radios. The dashboard shows the effective pause and ID while the lease is active.

### USB and TCP modem setup

Use a Repeater with the [protocol-2 GFSK packet API](https://github.com/yellowcooln/openHop_Repeater/blob/bb25fa127c3219ca6160d940c64a68109be6bde1/docs/modem-gfsk.md),
[Core duplex support](https://github.com/yellowcooln/pyMC_core/blob/bf63cccacd2c71b825acb501042de8ea532f1e7f/src/openhop_core/hardware/gfsk.py)
and modem firmware advertising both RX and TX (`0x30`). Configure the modem in Repeater first: use its open
serial port with device permissions for USB, or an authenticated connection for TCP. It must have working LoRa settings and allow local TX (`monitor` or `forward`, not
`no_tx`). Run GDFU Updater through the plugin manager. Leave `repeater_url` pointing to Repeater's
HTTP API, **not** the modem. No modem port, address or token belongs in the plugin.

1. Check the antenna and permitted power. Select the target bootloader’s profile before entering:
   **1 = 433.175 MHz**, **2 = 864.100 MHz**, or **3 = 915.000 MHz** (modem default).
   Modem transfers have succeeded over the air at 915 MHz. Profiles 1 and 2 remain untested over the air.
   The choices reflect Repeater support, not modem firmware support. Older hosts without a
   preset list offer only profile 3. Rejected selections never fall back to another band.
   Exit GDFU mode before changing the modem profile.
   Modem firmware controls local TX power. The bootloader’s reply power comes from
   `default_tx_power` in plugin settings (10–22 dBm, default 10). Restart the plugin after
   changing it. The Radio card shows the configured request, not measured output.
   The request is sent after START, not during discovery. It does not set normal LoRa power.
2. **Enter GDFU mode** requests a transmit-enabled lease. The plugin only listens until you
   select a target and confirm **Flash**. Use a beacon, never a trial flash, to check discovery:
   the target can erase its application before acknowledging START.
3. A local TX completion is not a target ACK. Progress advances only after the target confirms
   the expected offset. A cancellation cannot recall a frame already on air. If START was accepted
   the node may need another complete update. Keep USB recovery available.

### Reading the transfer counters

- **Modem busy retries** count extra local attempts after a confirmed pre-transmission refusal:
  `ERR_RADIO_BUSY` (`0x03`, modem not ready) or `ERR_CHANNEL_BUSY` (`0x0E`, channel guard).
  Only image DATA can retry. Both codes share three retries per frame, after 100, 200 and 400 ms.
  The modem gets a fresh tag each time; the target sees the same sequence, offset and bytes.
- **RF resends** count repeat sends after a missing target reply. The image-frame percentage
  counts each affected image frame once, even if it took several resends. Neither number counts
  a local refusal as an over-the-air transmission.

The log identifies the refusal, tag, GDFU sequence, wire offset, image byte offset and confirmed
progress. Busy on START, target power, init DATA or FINISH stops the job. So do exhausted retries,
an expired lease, a missing or invalid completion, a transport timeout or a radio fault. Check the
target before manually retrying; an unknown outcome does **not** mean nothing was transmitted.

## How the radio is handed over

**GDFU requires radio lease protocol 2** ([Repeater PR #660](https://github.com/openhop-dev/openhop_repeater/pull/660)).
If the API is missing, the protocol is older, or the host cannot lend the radio, GDFU mode is
unavailable. The plugin does not export or change the repeater configuration or restart services.

- Repeater reserves the selected radio and lends the chip or brokers packets over its existing
  modem connection. The plugin renews the 120-second lease every 30 seconds. A lost renewal stops work.
- Exit returns the radio. The idle timeout (10 minutes by default) and session limit (60 minutes)
  apply after any running transfer finishes. On native radios, **Cancel transfer** attempts ABORT and
  leaves GDFU mode active. On USB and TCP modems it stops packet requests and exits GDFU mode instead.
- On shutdown, the plugin closes the radio before acknowledging release. If entry is still
  blocked or the lease expires, Repeater must confirm the process has stopped before reopening
  the native chip. Recovery can take until lease expiry. The next discovery checks for `idle` and a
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
| `default_profile`      | `2`                     | Native GDFU profile. Modems default to 3.                                                      |
| `default_tx_power`     | `10`                    | Integer dBm (10–22): modem target default, or both ends on native. Restart plugin after edits. |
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
are allowed where the repeater is. The 864.1 and 915 MHz profiles are marked "not yet validated" upstream.

## Development

```bash
PYTHONPATH=src python3 -m pytest tests
node tests/test_transfer_ui.cjs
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
