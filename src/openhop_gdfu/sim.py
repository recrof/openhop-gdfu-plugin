"""A simulated radio and GDFU target bootloader.

Used by the tests and by `"simulate": true` in the plugin settings, which runs
the whole UI and flash flow on a repeater without touching its radio. It is a
simulation: it validates frames the way the bootloader contract says, nothing
more. Real RF behaviour (timing windows, losses) is only approximated.
"""

from __future__ import annotations

import queue
import random
import struct
import threading
import time

from . import protocol as p
from .firmware import crc16_nordic, parse_init_packet


class SimulatedTarget:
    def __init__(self, target_id=0x5EED1234, board_id=5, profile=2, loss=0.0, erase_s=0.3):
        self.target_id = target_id
        self.board_id = board_id
        self.profile = profile
        self.loss = loss
        self.erase_s = erase_s
        self.reset()
        self.flashed = None
        self.booted = False  # running the new application: silent from now on
        self.last_frame_at = 0.0

    def reset(self):
        self.session = 0
        self.confirmed = 0
        self.app_size = 0
        self.image = bytearray()
        self.init_len = 0
        self.crc = None
        self.last = None  # (sequence, offset) of the last DATA

    def beacon(self) -> p.Frame:
        return p.Frame(p.BEACON, profile=self.profile, target_id=self.target_id, payload=bytes([self.board_id]))

    def _reply(self, f: p.Frame, ok=True, code=0, offset=None) -> p.Frame:
        return p.Frame(
            p.ACK if ok else p.NACK,
            profile=self.profile,
            target_id=self.target_id,
            session_id=f.session_id,
            sequence=f.sequence,
            offset=(self.confirmed if offset is None else offset) if ok else code,
        )

    def handle(self, f: p.Frame):
        if f.target_id != self.target_id or self.booted:
            return None
        self.last_frame_at = time.monotonic()
        if f.type == p.START:
            if f.profile != self.profile:
                return self._reply(f, False, p.NACK_PROFILE)
            if self.session and f.session_id != self.session:
                return self._reply(f, False, p.NACK_BUSY)
            if f.session_id == 0 or len(f.payload) != 16:
                return self._reply(f, False, p.NACK_IMAGE_META)
            mode, sd, bl, app = struct.unpack("<B3xIII", f.payload)
            if mode != p.MODE_APPLICATION or app == 0 or app % 4:
                return self._reply(f, False, p.NACK_IMAGE_META)
            time.sleep(self.erase_s)
            self.reset()
            self.session, self.app_size = f.session_id, app
            return self._reply(f)
        if f.session_id != self.session or not self.session:
            return self._reply(f, False, p.NACK_SESSION)
        if f.type == p.SET_TX_POWER:
            ok = len(f.payload) == 1 and p.TX_POWER_MIN <= f.payload[0] <= p.TX_POWER_MAX
            return self._reply(f) if ok else self._reply(f, False, p.NACK_MALFORMED)
        if f.type == p.DATA:
            if self.last == (f.sequence, f.offset):
                return self._reply(f)  # duplicate: re-ACK, no write
            if f.offset != self.confirmed:
                return self._reply(f, False, p.NACK_SEQUENCE)
            if f.offset == 0:
                init = parse_init_packet(f.payload)
                self.crc, self.init_len = init.image_crc16, len(f.payload)
            else:
                if len(f.payload) % 4:
                    return self._reply(f, False, p.NACK_MALFORMED)
                self.image += f.payload
            self.confirmed += len(f.payload)
            self.last = (f.sequence, f.offset)
            return self._reply(f)
        if f.type == p.FINISH:
            image = bytes(self.image[: self.app_size])
            if crc16_nordic(image) != self.crc:
                self.reset()
                return self._reply(f, False, p.NACK_IMAGE_CRC)
            self.flashed = image
            reply = self._reply(f)
            self.reset()
            self.booted = True  # like the real bootloader: ACK, then reboot into the app
            return reply
        if f.type == p.ABORT:
            reply = self._reply(f)
            self.reset()
            return reply
        return None


class SimRadio:
    """Same surface as radio.Sx1262Gfsk."""

    def __init__(self, targets=None, beacon_interval_s=1.0):
        self.targets = targets if targets is not None else [SimulatedTarget()]
        self.beacon_interval_s = beacon_interval_s
        self._rx = queue.Queue()
        self._cancel = threading.Event()
        self._open = False
        self.freq_hz = 0
        self.tx_dbm = 10
        self._next_beacon = 0.0
        self.sent = []
        self.crc_errors = 0

    @property
    def is_open(self):
        return self._open

    def open(self):
        self._open = True

    def close(self):
        self._open = False

    def configure(self, freq_hz, tx_dbm):
        self.freq_hz, self.tx_dbm = freq_hz, tx_dbm

    def set_tx_power(self, dbm):
        self.tx_dbm = dbm

    def cancel(self):
        self._cancel.set()

    def _profile(self):
        for pid, prof in p.PROFILES.items():
            if prof["freq_hz"] == self.freq_hz:
                return pid
        return 0

    def send(self, frame: bytes, timeout_s=0.2, then_rx=True):
        f = p.decode(frame)
        self.sent.append(f)
        for t in self.targets:
            if t.loss and random.random() < t.loss:  # nosec B311 - simulation only
                continue
            reply = t.handle(f)
            if reply is None:
                continue
            if t.loss and random.random() < t.loss:  # nosec B311
                self.crc_errors += random.random() < 0.5  # nosec B311 - some losses arrive garbled
                continue
            self._rx.put(reply.encode())

    def recv(self, timeout_s, want_rssi=False):
        self._cancel.clear()
        until = time.monotonic() + timeout_s
        while time.monotonic() < until and not self._cancel.is_set():
            now = time.monotonic()
            if now >= self._next_beacon:
                self._next_beacon = now + self.beacon_interval_s
                for t in self.targets:
                    if t.session and now - t.last_frame_at > p.SESSION_TIMEOUT_MS / 1000:
                        t.reset()  # the bootloader gives up on a silent session
                    if t.profile == self._profile() and not t.session and not t.booted:
                        self._rx.put(t.beacon().encode())
            try:
                raw = self._rx.get(timeout=min(0.05, max(0.0, until - now)))
                return raw, (-60.0 - random.random() * 30 if want_rssi else None)  # nosec B311
            except queue.Empty:
                continue
        return None
