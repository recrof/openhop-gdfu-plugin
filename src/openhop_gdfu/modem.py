"""Packet transport for Repeater-owned USB and TCP modems. No direct connections."""

from __future__ import annotations

import re
import threading
from typing import Optional

from . import protocol as p
from .radio import MODEM_DEFAULT, MODEM_TYPES, RadioError, modem_preset
from .takeover import Takeover, TakeoverError


class ModemBusy(RadioError):
    """A correlated refusal before RF launch. The tag is still consumed."""

    status: int
    code: str

    def __init__(self, tag: int):
        self.tag = tag
        super().__init__(f"Modem busy: {self.code} (0x{self.status:02X}, tag={tag})")


class ModemRadioBusy(ModemBusy):
    status = 0x03
    code = "ERR_RADIO_BUSY"


class ModemChannelBusy(ModemBusy):
    status = 0x0E
    code = "ERR_CHANNEL_BUSY"


class LeasedModem:
    """One instance per duplex lease, not per firmware job.

    Engine holds its radio lock across a complete transfer, so discovery cannot
    steal early ACKs from Core's FIFO. Only cancellation crosses that boundary.
    """

    def __init__(self, takeover: Takeover):
        self._takeover = takeover
        self.profile = MODEM_DEFAULT
        self._lease_id = None
        self._principal = None
        self._endpoint = None
        self._stopped = threading.Event()
        self._tag = 0
        self.rearm_us: Optional[int] = None

    def open(self) -> None:
        state = self._takeover.load() or {}
        if (self._lease_id is not None or state.get("phase") != "active"
                or state.get("gfsk_tx") is not True or not state.get("lease_id")
                or state.get("hardware", {}).get("radio_type") not in MODEM_TYPES):
            raise RadioError("A fresh duplex modem lease is required")
        self.profile = state.get("gfsk_preset", MODEM_DEFAULT)
        if modem_preset(state["hardware"].get("gfsk_rx")) != self.profile:
            raise RadioError("Modem lease preset mismatch")
        self._endpoint = (state.get("radio_id"), state["hardware"]["radio_type"])
        self._lease_id = state["lease_id"]
        self._principal = state["token_id"]

    def configure(self, freq_hz: int, tx_dbm: Optional[int]) -> None:
        if freq_hz != p.PROFILES[self.profile]["freq_hz"] or tx_dbm is not None:
            raise RadioError("Modem frequency is fixed for this lease; firmware controls TX power")

    def cancel(self) -> None:
        self._stopped.set()

    def close(self) -> None:
        self.cancel()

    def _active(self) -> dict:
        state = self._takeover.load() or {}
        if (not self._lease_id or self._stopped.is_set() or state.get("phase") != "active"
                or state.get("lease_id") != self._lease_id or state.get("gfsk_tx") is not True
                or (state.get("radio_id"), state.get("hardware", {}).get("radio_type")) != self._endpoint
                or modem_preset(state.get("hardware", {}).get("gfsk_rx")) != self.profile
                or state.get("token_id") != self._principal or not state.get("token")):
            self.cancel()
            raise RadioError("Modem lease no longer active")
        return state

    def check_retry(self) -> None:
        # The local journal alone cannot establish that Repeater still owns
        # this endpoint. The host also checks expiry at the paced write.
        try:
            self._takeover.check_modem_retry(self._active())
        except TakeoverError as exc:
            self.cancel()
            raise RadioError(str(exc)) from None
        self._active()
        if self._tag >= 65535:
            self.cancel()
            raise RadioError("Modem tag space exhausted; start a new lease")

    def _call(self, action: str, **fields) -> dict:
        state = self._active()
        try:
            data = self._takeover.client.lease(
                action, state["token"], {"lease_id": self._lease_id, **fields}, timeout=10
            )
        except TakeoverError as exc:
            self.cancel()
            raise RadioError(str(exc)) from None
        self._active()  # Discard late responses after cancellation or handback.
        return data

    def recv(self, timeout_s: float, want_rssi: bool = False) -> Optional[tuple]:
        # One bounded broker poll (up to 200 ms even for a shorter ACK window).
        if timeout_s <= 0:
            return None
        data = self._call("gfsk_rx")
        if "packet" in data and data["packet"] is None:
            return None
        packet, rssi = data.get("packet"), data.get("rssi")
        if (not isinstance(packet, str) or not re.fullmatch(r"(?:[0-9a-fA-F]{2}){1,255}", packet)
                or isinstance(rssi, bool) or not isinstance(rssi, (int, float))
                or not -128 <= rssi <= 0):
            self.cancel()
            raise RadioError("Invalid GFSK receive response")
        return bytes.fromhex(packet), rssi if want_rssi else None

    def send(self, frame: bytes, timeout_s: float = 0.2, then_rx: bool = True) -> None:
        # Local completion only. The GDFU session checks a separate OTA ACK.
        if not 1 <= len(frame) <= 255:
            raise RadioError("Modem frame must contain 1–255 bytes")
        if self._tag >= 65535:
            self.cancel()
            raise RadioError("Modem tag space exhausted; start a new lease")
        self._tag += 1
        data = self._call("gfsk_tx", tag=self._tag, packet=frame.hex())
        tag, status = data.get("tag"), data.get("status")
        elapsed = data.get("rearm_us")
        if (type(tag) is not int or tag != self._tag or type(status) is not int
                or "rearm_us" not in data
                or (elapsed is not None and (type(elapsed) is not int or not 0 <= elapsed < 0xFFFFFFFF))):
            self.cancel()
            raise RadioError("Invalid modem TX confirmation; outcome unknown")
        # Both CMD_ERROR refusals and pre-launch GFSK_TX_RESULT refusals
        # have no TX-to-RX measurement. Never replay a contradictory result.
        if status in (ModemRadioBusy.status, ModemChannelBusy.status):
            if elapsed is not None:
                self.cancel()
                raise RadioError("Invalid modem busy confirmation with rearm timing; outcome unknown")
            if status == ModemRadioBusy.status:
                raise ModemRadioBusy(tag)
            raise ModemChannelBusy(tag)
        if status != 0:
            self.cancel()
            raise RadioError("Modem TX timeout or radio fault; outcome unknown")
        self.rearm_us = elapsed
