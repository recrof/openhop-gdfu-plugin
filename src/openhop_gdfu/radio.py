"""The repeater's SX1262, driven in GFSK for GDFU.

Board bring-up (SPI or CH341 transport, GPIO backend, Waveshare manual CS,
enable pins, DIO3 TCXO, DIO2 RF switch, TXEN/RXEN) is openhop_core's own
SX1262Radio, constructed from the repeater's configuration exactly the way the
repeater constructs it. Once the chip is up, this module reprograms it for the
GDFU link with raw SX126x commands; the values are the GDFU target's, ported
from GDFU Updater's sx1262_gfsk.c, so both ends match by construction.

Only one process can own the chip. The plugin calls open() only after the
repeater has let go of it (see takeover.py).
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Optional

from .protocol import PROFILES

log = logging.getLogger("gdfu.radio")

# Opcodes (SX1261/2 datasheet chapter 13)
OP_SET_SLEEP = 0x84
OP_SET_STANDBY = 0x80
OP_SET_TX = 0x83
OP_SET_RX = 0x82
OP_CALIBRATE_IMAGE = 0x98
OP_SET_PA_CONFIG = 0x95
OP_SET_DIO_IRQ_PARAMS = 0x08
OP_GET_IRQ_STATUS = 0x12
OP_CLEAR_IRQ_STATUS = 0x02
OP_SET_RF_FREQUENCY = 0x86
OP_SET_PACKET_TYPE = 0x8A
OP_SET_TX_PARAMS = 0x8E
OP_SET_MODULATION_PARAMS = 0x8B
OP_SET_PACKET_PARAMS = 0x8C
OP_SET_BUFFER_BASE_ADDR = 0x8F
OP_GET_RX_BUFFER_STATUS = 0x13
OP_GET_PACKET_STATUS = 0x14
OP_WRITE_REGISTER = 0x0D
OP_READ_REGISTER = 0x1D
OP_WRITE_BUFFER = 0x0E
OP_READ_BUFFER = 0x1E
OP_SET_RX_TX_FALLBACK_MODE = 0x93

STDBY_RC = 0x00
STDBY_XOSC = 0x01  # keeps the TCXO/crystal running: RX starts without its 5 ms wake-up
FALLBACK_STDBY_XOSC = 0x30
BITRATE_BPS = 80_000

IRQ_TX_DONE = 1 << 0
IRQ_RX_DONE = 1 << 1
IRQ_CRC_ERR = 1 << 6
IRQ_TIMEOUT = 1 << 9
IRQ_MASK = IRQ_TX_DONE | IRQ_RX_DONE | IRQ_CRC_ERR | IRQ_TIMEOUT

REG_SYNC_WORD = 0x06C0
REG_TX_MODULATION = 0x0889  # errata 15.1: bit 2 set for GFSK
REG_RX_GAIN = 0x08AC

XTAL_HZ = 32_000_000
BITRATE_BPS = 80_000
DEVIATION_HZ = 28_000
PULSE_BT_0_5 = 0x09
RX_BW_187_2_KHZ = 0x12
PREAMBLE_BITS = 32
PREAMBLE_DET_16 = 0x05
SYNC_BITS = 16
SYNC_WORD = (0x13, 0x37)
CRC_2_BYTE = 0x02
WHITENING_ON = 0x01

SUPPORTED_RADIO_TYPES = ("sx1262", "sx1262_ch341")
MODEM_TYPES = ("modem_usb", "modem_tcp")


class RadioError(RuntimeError):
    pass


def frf(freq_hz: int) -> int:
    return (int(freq_hz) << 25) // XTAL_HZ


def modulation_params() -> tuple:
    br = (32 * XTAL_HZ) // BITRATE_BPS
    fdev = (DEVIATION_HZ << 25) // XTAL_HZ
    return (
        (br >> 16) & 0xFF,
        (br >> 8) & 0xFF,
        br & 0xFF,
        PULSE_BT_0_5,
        RX_BW_187_2_KHZ,
        (fdev >> 16) & 0xFF,
        (fdev >> 8) & 0xFF,
        fdev & 0xFF,
    )


def packet_params(length: int) -> tuple:
    return (
        (PREAMBLE_BITS >> 8) & 0xFF,
        PREAMBLE_BITS & 0xFF,
        PREAMBLE_DET_16,
        SYNC_BITS,
        0x00,  # no address filtering
        0x01,  # variable length
        length & 0xFF,
        CRC_2_BYTE,
        WHITENING_ON,
    )


_RX_PACKET_PARAMS = packet_params(0xFF)


def calibrate_image_args(freq_hz: int) -> tuple:
    # Datasheet table 9-2.
    if freq_hz > 900_000_000:
        return (0xE1, 0xE9)
    if freq_hz > 800_000_000:
        return (0xD7, 0xDB)
    return (0x6B, 0x6F)





def airtime_s(length: int) -> float:
    """On-air time of one GDFU frame: preamble, sync, length byte, payload, CRC, PA ramp."""
    bits = PREAMBLE_BITS + 16 + 8 + 8 * length + 16
    return bits / BITRATE_BPS + 0.0002


def _int(value, default=None):
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(round(value))
    text = str(value).strip()
    try:
        return int(text, 0)  # decimal, or hex/octal such as "0x12"
    except ValueError:
        # The repeater's config can hold numbers as floats, e.g. "869618000.0".
        return int(round(float(text)))


MODEM_DEFAULT = 3


def modem_preset(rx):
    if isinstance(rx, dict):
        preset, hz = rx.get("preset"), rx.get("frequency_hz")
        if (type(preset) is int and preset in PROFILES and type(hz) is int
                and hz == PROFILES[preset]["freq_hz"]):
            return preset
    return None


def modem_options(hw, out):
    """Project host choices only; absence (not an invalid list) means legacy."""
    if "gfsk_presets" not in hw:
        return
    rows = hw["gfsk_presets"]
    ids = []
    if isinstance(rows, list) and len(rows) <= len(PROFILES):
        ids = [modem_preset(row) for row in rows]
    if None in ids or len(set(ids)) != len(ids) or MODEM_DEFAULT not in ids:
        out.update(supported=False, reason="Invalid Repeater GFSK presets")
        return
    out["gfsk_presets"] = [{"preset": i, "frequency_hz": PROFILES[i]["freq_hz"]} for i in ids]


def hardware_summary(hw: dict, modem_profile=MODEM_DEFAULT) -> dict:
    """What the UI shows about the repeater's radio, and whether GDFU can use it."""
    radio_type = str(hw.get("radio_type") or "").strip().lower()
    radios = hw.get("radios")
    radio = hw.get("radio")
    if not isinstance(radio, dict):
        radio = {}
    out = {
        "radio_type": radio_type or None,
        "mesh_frequency_hz": _int(radio.get("frequency")) if radio.get("frequency") else None,
        "supported": False,
        "reason": None,
    }
    if isinstance(radios, list) and len([r for r in radios if isinstance(r, dict)]) > 1:
        out["reason"] = "multi-radio hosts must grant one selected endpoint"
    elif radio_type in ("", "none", "null", "disabled", "off", "no_radio"):
        out["reason"] = "the repeater has no radio configured"
    elif radio_type in MODEM_TYPES:
        rx = hw.get("gfsk_rx")
        if (hw["radio_type"] == radio_type and not radios and not hw.get("fabric")
                and modem_preset(rx) == modem_profile):
            out.update(supported=True, profile=modem_profile, firmware_power=True)
        else:
            out["reason"] = "Missing or mismatched modem GFSK preset"
    elif radio_type not in SUPPORTED_RADIO_TYPES:
        out["reason"] = f"unsupported radio {radio_type!r}; use SX1262, CH341 or a duplex USB/TCP modem"
    elif not isinstance(hw.get("sx1262"), dict):
        out["reason"] = "the repeater configuration has no sx1262 section"
    else:
        out["supported"] = True
    return out


class Sx1262Gfsk:
    """Owns the chip for the length of a GDFU mode session."""

    def __init__(self, hw: dict):
        self.hw = hw
        self._radio = None  # openhop_core SX1262Radio
        self._transport = None  # Retain even if the SX1262 constructor fails.
        self._lora = None  # its SX126x
        self._lock = threading.RLock()
        self._cancel = threading.Event()
        self.freq_hz = 0
        self.tx_dbm = 10
        self.max_tx_dbm = 22
        self._rx_armed = False
        # Time from TX_DONE seen to RX armed, ms. The target answers within about
        # 1-2 ms, so this must stay well under that.
        self.turnaround_ms = None
        self.crc_errors = 0  # frames heard with a bad CRC, since open

    # -- bring-up ---------------------------------------------------------

    def _build_radio(self):
        from openhop_core.hardware.sx1262_wrapper import SX1262Radio  # type: ignore

        hw = self.hw
        radio_type = str(hw.get("radio_type") or "").lower().strip()
        spi = hw.get("sx1262") or {}
        radio = hw.get("radio") or {}
        kwargs = {
            "bus_id": _int(spi.get("bus_id"), 0),
            "cs_id": _int(spi.get("cs_id"), 0),
            "cs_pin": _int(spi.get("cs_pin"), -1),
            "reset_pin": _int(spi.get("reset_pin"), -1),
            "busy_pin": _int(spi.get("busy_pin"), -1),
            "irq_pin": _int(spi.get("irq_pin"), -1),
            "txen_pin": _int(spi.get("txen_pin"), -1),
            "rxen_pin": _int(spi.get("rxen_pin"), -1),
            "txled_pin": _int(spi.get("txled_pin"), -1),
            "rxled_pin": _int(spi.get("rxled_pin"), -1),
            "use_dio3_tcxo": bool(spi.get("use_dio3_tcxo", False)),
            "dio3_tcxo_voltage": float(spi.get("dio3_tcxo_voltage", 1.8)),
            "use_dio2_rf": bool(spi.get("use_dio2_rf", False)),
            "is_waveshare": bool(spi.get("is_waveshare", False)),
            # LoRa settings only matter for begin(); GFSK replaces them.
            "frequency": _int(radio.get("frequency"), 869_525_000),
            "tx_power": _int(radio.get("tx_power"), 14),
            "spreading_factor": _int(radio.get("spreading_factor"), 8),
            "bandwidth": _int(radio.get("bandwidth"), 62_500),
            "coding_rate": _int(radio.get("coding_rate"), 8),
            "preamble_length": _int(radio.get("preamble_length"), 16),
            "sync_word": _int(radio.get("sync_word"), 0x12),
        }
        en_pin = _int(spi.get("en_pin"), None)
        if en_pin is not None:
            kwargs["en_pin"] = en_pin
        if isinstance(spi.get("en_pins"), list):
            kwargs["en_pins"] = [_int(p) for p in spi["en_pins"]]
        if "gpio_chip" in spi:
            kwargs["gpio_chip"] = _int(spi.get("gpio_chip"), 0)
        if "use_gpiod_backend" in spi:
            kwargs["use_gpiod_backend"] = bool(spi.get("use_gpiod_backend"))
        if "radio_timing_delay" in spi:
            kwargs["radio_timing_delay"] = float(spi["radio_timing_delay"])
        if radio_type == "sx1262_ch341":
            from openhop_core.hardware.lora.LoRaRF.SX126x import set_spi_transport  # type: ignore
            from openhop_core.hardware.transports.ch341_spi_transport import (  # type: ignore
                CH341SPITransport,
            )

            ch = hw.get("ch341") or {}
            serial = ch.get("serial_number") or ch.get("serial")
            transport = CH341SPITransport(
                vid=_int(ch.get("vid"), 0x1A86),
                pid=_int(ch.get("pid"), 0x5512),
                bus=_int(ch.get("bus"), None),
                address=_int(ch.get("address", ch.get("device_address")), None),
                serial_number=(str(serial).strip() or None) if serial is not None else None,
                auto_setup_gpio=True,
                set_as_global_gpio=True,
            )
            self._transport = transport
            set_spi_transport(transport)
            kwargs["spi_transport"] = transport
            kwargs["gpio_manager"] = transport.gpio_manager
        # Cap: a board with an external PA declares its limit here.
        self.max_tx_dbm = max(10, min(22, _int(spi.get("gdfu_max_tx_dbm"), 22)))
        return SX1262Radio(**kwargs)

    def open(self) -> None:
        with self._lock:
            if self._radio is not None:
                return
            try:
                radio = self._build_radio()
                self._radio = radio  # Retain partial bring-up until cleanup is confirmed.
                self._lora = radio.lora
                # No running asyncio loop: begin starts no RX task.
                if not radio.begin():
                    raise RadioError("SX1262 did not initialise; is the repeater still holding it?")
            except SystemExit as exc:
                raise RadioError("Native GPIO initialization failed") from exc
            self._lora = radio.lora  # begin() creates/replaces the low-level chip object.
            log.info("SX1262 opened for GDFU (%s)", self.hw.get("radio_type"))

    def _close_bridge(self) -> None:
        # CH341SPITransport.close() leaves Core's adapter in the registry.
        # Hand back exactly our bridge, never reset all adapters.
        bridge = getattr(self._transport, "_ch341", None)
        if bridge is not None:
            bridge.close()
        self._transport = None

    def close(self) -> None:
        with self._lock:
            radio = self._radio
            if radio is None:
                self._close_bridge()
                return
            try:
                self._front_end(False, radio=radio)
            except Exception:
                log.debug("sleep before close failed", exc_info=True)
            # Older Core GPIO workers can remain in a 30 s IRQ poll after a
            # 2 s cleanup join. Wait for them before acknowledging closed pins.
            manager = getattr(radio, "_gpio_manager", None)
            workers = []
            for kind in ("edge", "led"):
                events = getattr(manager, f"_{kind}_stop_events", {})
                threads = getattr(manager, f"_{kind}_threads", {})
                if isinstance(events, dict) and isinstance(threads, dict):
                    for event in list(events.values()):
                        event.set()
                    workers.extend(threads.values())
            deadline = time.monotonic() + 32
            for worker in workers:
                worker.join(timeout=max(0, deadline - time.monotonic()))
                if worker.is_alive():
                    raise RadioError("GPIO worker has not released its pin")
            radio.cleanup()  # Includes sleep; a second sleep waits on BUSY unnecessarily.
            self._radio = self._lora = None
            self._close_bridge()
            log.info("SX1262 released")

    @property
    def is_open(self) -> bool:
        return self._radio is not None

    # -- raw commands -----------------------------------------------------

    def _busy_wait(self, timeout_ms: int = 100) -> None:
        if self._lora.busyCheck(timeout_ms):
            raise RadioError("SX1262 BUSY did not drop")

    def _cmd(self, opcode: int, *args: int) -> None:
        self._busy_wait()
        self._lora._writeBytes(opcode, tuple(a & 0xFF for a in args), len(args))

    def _read(self, opcode: int, n: int, address: tuple = ()) -> tuple:
        self._busy_wait()
        out = self._lora._readBytes(opcode, n, address, len(address))
        if len(out) < n:
            raise RadioError(f"short SPI read for opcode 0x{opcode:02X}")
        return out

    def _write_reg(self, addr: int, values: tuple) -> None:
        self._cmd(OP_WRITE_REGISTER, (addr >> 8) & 0xFF, addr & 0xFF, *values)

    def _read_reg(self, addr: int) -> int:
        # opcode, addrH, addrL, then status + data
        return self._read(OP_READ_REGISTER, 2, ((addr >> 8) & 0xFF, addr & 0xFF))[1]

    def _irq(self) -> int:
        st = self._read(OP_GET_IRQ_STATUS, 3)
        return (st[1] << 8) | st[2]

    def _clear_irq(self) -> None:
        self._cmd(OP_CLEAR_IRQ_STATUS, 0xFF, 0xFF)

    def _standby(self, mode: int = STDBY_XOSC) -> None:
        # STDBY_XOSC, not STDBY_RC: RC mode stops the TCXO, and openhop_core sets
        # it up with a 5 ms start-up delay that every later RX would wait out.
        self._cmd(OP_SET_STANDBY, mode)
        self._rx_armed = False

    def _arm_rx(self) -> None:
        """Continuous RX, as few SPI transactions as possible (time-critical after TX)."""
        lora = self._lora
        lora._writeBytes(OP_SET_PACKET_PARAMS, _RX_PACKET_PARAMS, len(_RX_PACKET_PARAMS))
        lora._writeBytes(OP_SET_RX, (0xFF, 0xFF, 0xFF), 3)  # continuous: a bad-CRC packet costs only that one
        self._rx_armed = True
        # Clearing after SetRx is safe: no frame can complete in the microseconds since.
        lora._writeBytes(OP_CLEAR_IRQ_STATUS, (0xFF, 0xFF), 2)

    def _front_end(self, tx: bool, radio=None) -> None:
        radio = radio or self._radio
        control = getattr(radio, "_control_tx_rx_pins", None)
        if callable(control):
            control(tx_mode=tx)

    # -- GFSK -------------------------------------------------------------

    def configure(self, freq_hz: int, tx_dbm: int) -> None:
        """Program the GDFU link. TCXO, regulator and RF switch stay as begin() set them."""
        with self._lock:
            if self._radio is None:
                raise RadioError("radio is not open")
            self._standby(STDBY_RC)  # image calibration wants STDBY_RC
            self._cmd(OP_CALIBRATE_IMAGE, *calibrate_image_args(freq_hz))
            time.sleep(0.005)
            self._standby(STDBY_XOSC)
            self._cmd(OP_SET_PACKET_TYPE, 0x00)  # GFSK
            # After TX the chip waits in STDBY_XOSC, a few tens of us from RX.
            self._cmd(OP_SET_RX_TX_FALLBACK_MODE, FALLBACK_STDBY_XOSC)
            f = frf(freq_hz)
            self._cmd(OP_SET_RF_FREQUENCY, (f >> 24) & 0xFF, (f >> 16) & 0xFF, (f >> 8) & 0xFF, f & 0xFF)
            # SX1262 high-power PA: paDutyCycle 4, hpMax 7, device 0, lut 1
            self._cmd(OP_SET_PA_CONFIG, 0x04, 0x07, 0x00, 0x01)
            self._set_tx_power(tx_dbm)
            self._cmd(OP_SET_MODULATION_PARAMS, *modulation_params())
            self._cmd(OP_SET_PACKET_PARAMS, *packet_params(0xFF))
            self._write_reg(REG_SYNC_WORD, SYNC_WORD)
            v = self._read_reg(REG_TX_MODULATION)
            self._write_reg(REG_TX_MODULATION, (v | 0x04,))
            self._write_reg(REG_RX_GAIN, (0x96,))
            self._cmd(OP_SET_BUFFER_BASE_ADDR, 0x00, 0x00)
            self._cmd(
                OP_SET_DIO_IRQ_PARAMS,
                (IRQ_MASK >> 8) & 0xFF,
                IRQ_MASK & 0xFF,
                (IRQ_MASK >> 8) & 0xFF,
                IRQ_MASK & 0xFF,
                0,
                0,
                0,
                0,
            )
            self._clear_irq()
            self.freq_hz = int(freq_hz)
            log.info("SX1262 GFSK ready: %.3f MHz, %d dBm", freq_hz / 1e6, self.tx_dbm)

    def _set_tx_power(self, dbm: int) -> None:
        dbm = max(-9, min(int(dbm), self.max_tx_dbm, 22))
        self._cmd(OP_SET_TX_PARAMS, dbm & 0xFF, 0x04)  # 200 us ramp, as the target
        self.tx_dbm = dbm

    def set_tx_power(self, dbm: int) -> None:
        with self._lock:
            self._standby()
            self._set_tx_power(dbm)

    def cancel(self) -> None:
        self._cancel.set()

    def send(self, frame: bytes, timeout_s: float = 0.2, then_rx: bool = True) -> None:
        """Transmit one frame; with then_rx, be listening again as soon as it is out.

        A GDFU target answers about 1-2 ms after our frame ends and its whole ACK
        lasts about 4 ms, so the TX->RX switch is done here, not by the caller.
        """
        if not 0 < len(frame) <= 255:
            raise RadioError("frame length out of range")
        with self._lock:
            self._standby()
            self._cmd(OP_SET_PACKET_PARAMS, *packet_params(len(frame)))
            self._clear_irq()
            self._cmd(OP_WRITE_BUFFER, 0x00, *frame)
            self._front_end(True)
            ok = False
            try:
                self._cmd(OP_SET_TX, 0, 0, 0)  # no chip timeout; ours below
                t0 = time.monotonic()
                until = t0 + timeout_s
                # Sleep through most of the air time, then poll without sleeping.
                nap = airtime_s(len(frame)) - 0.0015
                if nap > 0:
                    time.sleep(nap)
                lora = self._lora
                while True:
                    st = lora._readBytes(OP_GET_IRQ_STATUS, 3, (), 0)
                    if len(st) == 3 and st[2] & IRQ_TX_DONE:
                        break
                    if time.monotonic() > until:
                        raise RadioError("TX_DONE never came")
                done = time.monotonic()
                self._front_end(False)
                if then_rx:
                    self._arm_rx()
                    self.turnaround_ms = (time.monotonic() - done) * 1000
                ok = True
            finally:
                if not ok:
                    try:
                        self._standby()
                    finally:
                        self._front_end(False)

    def recv(self, timeout_s: float, want_rssi: bool = False) -> Optional[tuple]:
        """Listen up to timeout_s. Returns (bytes, rssi_dbm|None) or None."""
        self._cancel.clear()
        with self._lock:
            # Leave RX alone if it is already running (just after send(), or after a
            # previous recv()): a frame may be arriving now, and re-arming loses it.
            if not self._rx_armed:
                self._busy_wait()
                self._front_end(False)
                self._arm_rx()
            ok = False
            try:
                until = time.monotonic() + timeout_s
                while time.monotonic() < until and not self._cancel.is_set():
                    irq = self._irq()
                    if not irq & (IRQ_RX_DONE | IRQ_CRC_ERR):
                        time.sleep(0.002)
                        continue
                    self._clear_irq()
                    if irq & IRQ_CRC_ERR:
                        self.crc_errors += 1  # heard, but garbled: overload, collision or weak
                        continue
                    if not irq & IRQ_RX_DONE:
                        continue
                    st = self._read(OP_GET_RX_BUFFER_STATUS, 3)
                    length, start = st[1], st[2]
                    if length == 0:
                        continue
                    rssi = None
                    if want_rssi:
                        ps = self._read(OP_GET_PACKET_STATUS, 4)
                        # GFSK layout: status, RxStatus, RssiSync, RssiAvg
                        rssi = -ps[2] / 2.0
                    data = self._read(OP_READ_BUFFER, length + 1, (start,))[1:]
                    ok = True
                    return bytes(data), rssi
                ok = True
                return None
            finally:
                if not ok:
                    self._standby()  # after an error, a known state; otherwise keep listening
