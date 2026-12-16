"""GDFU v1 RF frame codec and protocol constants.

The contract is gdfu-bootloader's docs/PROTOCOL_DFU_GFSK.md. Frames are a
30-byte big-endian header, 0-192 payload bytes and a CRC32 (zlib / IEEE 802.3,
big-endian) over everything before it: 34-226 bytes on air.
"""

from __future__ import annotations

import struct
import zlib
from dataclasses import dataclass, field

MAGIC = b"GDFU"
PROTOCOL_VERSION = 1
HEADER_SIZE = 30
CRC_SIZE = 4
MAX_PAYLOAD = 192
MIN_FRAME_SIZE = HEADER_SIZE + CRC_SIZE
MAX_FRAME_SIZE = HEADER_SIZE + MAX_PAYLOAD + CRC_SIZE

_HEADER = struct.Struct(">4sBBBBIQIIH")
assert _HEADER.size == HEADER_SIZE

# Packet types
BEACON = 1
START = 2
READY = 3
DATA = 4
ACK = 5
NACK = 6
STATUS = 7
FINISH = 8
COMPLETE = 9
ABORT = 10
ERROR = 11
SET_TX_POWER = 12

PACKET_NAMES = {
    BEACON: "BEACON",
    START: "START",
    READY: "READY",
    DATA: "DATA",
    ACK: "ACK",
    NACK: "NACK",
    STATUS: "STATUS",
    FINISH: "FINISH",
    COMPLETE: "COMPLETE",
    ABORT: "ABORT",
    ERROR: "ERROR",
    SET_TX_POWER: "SET_TX_POWER",
}

# Profiles: every one is GFSK 80 kbit/s, +-28 kHz, BT 0.5, 187.2 kHz RX BW.
PROFILES = {
    1: {"id": 1, "name": "433", "freq_hz": 433_175_000, "label": "433.175 MHz", "validated": True},
    2: {"id": 2, "name": "868", "freq_hz": 864_100_000, "label": "864.100 MHz", "validated": False},
    3: {"id": 3, "name": "915", "freq_hz": 915_000_000, "label": "915.000 MHz", "validated": False},
}
DEFAULT_PROFILE = 2

TX_POWER_MIN = 10
TX_POWER_MAX = 22
TX_POWER_DEFAULT = 10

# Timing (ms), from the contract and from GDFU Updater's measurements.
BEACON_INTERVAL_MS = 5000
SESSION_TIMEOUT_MS = 30000
DATA_ACK_TIMEOUT_MS = 2000
CONTROL_TIMEOUT_MS = 10000
START_ACK_TIMEOUT_MS = 15000
FINISH_ACK_TIMEOUT_MS = 2000
MAX_RETRIES = 5
# A DATA resend at the contract's 2 s lands exactly on the target's RX re-arm
# boundary, the one moment it is deaf. GDFU Updater resends at 450 ms and keeps
# the contract's total patience (5 x 2 s) through the try count.
DATA_RESEND_MS = 450
DATA_TRIES = (DATA_ACK_TIMEOUT_MS * MAX_RETRIES) // DATA_RESEND_MS + 1
# The target ACKs about 1-2 ms after a DATA frame ends and the ACK lasts ~4 ms,
# so after ~30 ms of silence it is not coming: resend then, and back off
# (30, 60, 120, 240, then DATA_RESEND_MS) in case the target is busy writing
# flash. Total patience stays the contract's 5 x 2 s.
DATA_FIRST_RESEND_MS = 30


def data_resend_schedule_ms() -> list:
    """Per-try ACK waits for one DATA frame, in ms; they add up to the full patience."""
    patience = DATA_ACK_TIMEOUT_MS * MAX_RETRIES
    waits, total, w = [], 0, min(DATA_FIRST_RESEND_MS, DATA_RESEND_MS)
    while total < patience:
        waits.append(w)
        total += w
        w = min(DATA_RESEND_MS, w * 2)
    return waits

# After an ACK the target writes flash and re-arms RX (TCXO start included);
# a frame whose preamble arrives sooner is lost.
TARGET_TURNAROUND_MS = 10

# START payload update_mode bits (Nordic dfu_start_packet_t)
MODE_SOFTDEVICE = 0x01
MODE_BOOTLOADER = 0x02
MODE_APPLICATION = 0x04

# NACK codes (carried in the offset field)
NACK_VERSION = 1
NACK_PROFILE = 2
NACK_TARGET = 3
NACK_SESSION = 4
NACK_MALFORMED = 5
NACK_SEQUENCE = 6
NACK_RETRIES = 7
NACK_IMAGE_META = 8
NACK_IMAGE_CRC = 9
NACK_BOARD = 10
NACK_FLASH = 11
NACK_RESERVED = 12
NACK_RADIO = 13
NACK_BUSY = 14
NACK_NOT_GFSK_BOOTLOADER = 15

NACK_TEXT = {
    NACK_VERSION: "unsupported protocol version",
    NACK_PROFILE: "profile mismatch: pick the profile the target's bootloader was built for",
    NACK_TARGET: "wrong target",
    NACK_SESSION: "wrong or expired session",
    NACK_MALFORMED: "malformed frame",
    NACK_SEQUENCE: "sequence or offset mismatch",
    NACK_RETRIES: "retry budget exhausted",
    NACK_IMAGE_META: "image metadata, size or board refused",
    NACK_IMAGE_CRC: "image CRC check failed",
    NACK_BOARD: "image metadata or board mismatch",
    NACK_FLASH: "flash error on the target",
    NACK_RESERVED: "reserved error",
    NACK_RADIO: "target radio fault",
    NACK_BUSY: "target busy with another session",
    NACK_NOT_GFSK_BOOTLOADER: "bootloader image is not a GFSK build for this board and band",
}

# BEACON payload board IDs. Append-only upstream; the index is the ID.
BOARD_NAMES = {
    1: "heltec_t114",
    2: "promicro_nrf52840",
    3: "sensecap_solar_p1",
    4: "wiscore_rak3401",
    5: "wiscore_rak4631_board",
    6: "xiao_nrf52840_ble",
    7: "xiao_nrf52840_ble_sense",
    8: "wio_tracker_l1",
}

BOARD_LABELS = {
    1: "Heltec T114",
    2: "ProMicro nRF52840",
    3: "SenseCAP Solar P1",
    4: "RAK3401",
    5: "RAK4631",
    6: "XIAO nRF52840",
    7: "XIAO nRF52840 Sense",
    8: "Wio Tracker L1",
}


class FrameError(ValueError):
    """A received byte string is not a valid GDFU v1 frame."""


@dataclass
class Frame:
    type: int
    profile: int = 0
    target_id: int = 0
    session_id: int = 0
    sequence: int = 0
    offset: int = 0
    payload: bytes = field(default=b"")
    flags: int = 0
    version: int = PROTOCOL_VERSION

    def encode(self) -> bytes:
        payload = bytes(self.payload)
        if len(payload) > MAX_PAYLOAD:
            raise FrameError(f"payload {len(payload)} > {MAX_PAYLOAD}")
        head = _HEADER.pack(
            MAGIC,
            self.version & 0xFF,
            self.type & 0xFF,
            self.profile & 0xFF,
            self.flags & 0xFF,
            self.target_id & 0xFFFFFFFF,
            self.session_id & 0xFFFFFFFFFFFFFFFF,
            self.sequence & 0xFFFFFFFF,
            self.offset & 0xFFFFFFFF,
            len(payload),
        )
        body = head + payload
        return body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)

    @property
    def type_name(self) -> str:
        return PACKET_NAMES.get(self.type, f"type{self.type}")


def decode(raw: bytes) -> Frame:
    """Decode one frame; raise FrameError for anything the contract rejects."""
    raw = bytes(raw)
    if len(raw) < MIN_FRAME_SIZE:
        raise FrameError("short")
    magic, version, ptype, profile, flags, target, session, seq, offset, length = _HEADER.unpack_from(raw)
    if magic != MAGIC:
        raise FrameError("magic")
    if version != PROTOCOL_VERSION:
        raise FrameError("version")
    if flags != 0:
        raise FrameError("flags")
    if length > MAX_PAYLOAD:
        raise FrameError("length")
    if len(raw) != HEADER_SIZE + length + CRC_SIZE:
        raise FrameError("size")
    (crc,) = struct.unpack_from(">I", raw, HEADER_SIZE + length)
    if crc != (zlib.crc32(raw[: HEADER_SIZE + length]) & 0xFFFFFFFF):
        raise FrameError("CRC")
    return Frame(
        type=ptype,
        profile=profile,
        target_id=target,
        session_id=session,
        sequence=seq,
        offset=offset,
        payload=raw[HEADER_SIZE : HEADER_SIZE + length],
        flags=flags,
        version=version,
    )


def start_payload(mode: int, sd_size: int = 0, bl_size: int = 0, app_size: int = 0) -> bytes:
    """Nordic dfu_start_packet_t, packed little-endian: 16 bytes."""
    return struct.pack("<B3xIII", mode & 0xFF, sd_size, bl_size, app_size)


def data_chunk_len(remaining: int) -> int:
    """Full 192-byte frames, then a tail rounded up to a multiple of 4."""
    if remaining <= 0:
        return 0
    if remaining >= MAX_PAYLOAD:
        return MAX_PAYLOAD
    return (remaining + 3) & ~3


def start_ack_timeout_ms(image_bytes: int) -> int:
    """The target erases every page before it ACKs START: ~85 ms per 4 KiB."""
    pages = (image_bytes + 4095) // 4096
    return max(START_ACK_TIMEOUT_MS, pages * 100 + 3000)


def board_label(board_id: int) -> str:
    return BOARD_LABELS.get(board_id, "unknown board" if board_id == 0 else f"board #{board_id}")


def nack_text(code: int) -> str:
    return NACK_TEXT.get(code, f"error {code}")


def format_target_id(target_id: int) -> str:
    return f"{target_id & 0xFFFFFFFF:08X}"


def parse_target_id(text) -> int:
    if isinstance(text, int):
        value = text
    else:
        s = str(text).strip()
        if s.lower().startswith("gdfu:"):
            s = s[5:]
        if s.lower().startswith("0x"):
            s = s[2:]
        if not s or len(s) > 8:
            raise ValueError("target ID must be 1-8 hex digits")
        value = int(s, 16)
    if not 0 < value <= 0xFFFFFFFF:
        raise ValueError("target ID must be a nonzero 32-bit value")
    return value
