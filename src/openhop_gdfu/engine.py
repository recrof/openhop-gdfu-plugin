"""GDFU mode: who holds the radio, what it hears, and the transfer itself.

Modes: off -> entering -> ready (listening for beacons) <-> flashing -> leaving -> off.
The selected radio cannot repeat while borrowed. To limit disruption the
mode ends on its own: after idle_timeout_minutes with no one watching the page,
after max_session_minutes in any case, and whenever the plugin stops.
A transfer in progress holds the mode open until it ends; it is never cut
short by a timer, because START has already erased the target's application.
"""

from __future__ import annotations

import collections
import logging
import secrets
import threading
import time
from typing import Any, Callable, Optional

from . import protocol as p
from .firmware import FirmwarePackage
from .modem import PROFILE as MODEM_PROFILE, LeasedModem, ModemBusy
from .radio import MODEM_TYPES, RadioError
from .takeover import ENTRY_RESUME_WINDOW_S, Takeover, TakeoverError

log = logging.getLogger("gdfu.engine")

TARGET_STALE_S = 30  # six missed beacons
FINISH_PROBE_S = 2 * p.BEACON_INTERVAL_MS / 1000  # beacons to wait for after an unanswered FINISH
LISTEN_SLICE_S = 0.5
# One shared budget per image frame, including any target-ACK resends.
MODEM_BUSY_BACKOFF_S = (0.1, 0.2, 0.4)


class FinishUnconfirmed(Exception):
    """Every byte confirmed, FINISH unanswered, bootloader silent: probably booted."""


class Cancelled(Exception):
    pass


class GdfuEngine:
    def __init__(
        self,
        settings: dict,
        takeover: Takeover,
        radio_factory: Callable[[dict], Any],
        on_change: Optional[Callable[[], None]] = None,
    ):
        self.settings = settings
        self.takeover = takeover
        self.takeover.on_note = self._log
        self.radio_factory = radio_factory
        self.on_change = on_change or (lambda: None)
        self.radio: Any = None
        self.mode = "off"
        self.error: Optional[str] = None
        self._native_profile = int(settings.get("default_profile", p.DEFAULT_PROFILE))
        self.default_tx_power = settings.get("default_tx_power", p.TX_POWER_DEFAULT)
        self.tx_power = int(self.default_tx_power)
        self.targets: dict[int, dict] = {}
        self.job: Optional[dict] = None
        self.entered_at: Optional[float] = None
        self.last_activity = time.time()
        self.logs = collections.deque(maxlen=300)
        self._lock = threading.RLock()
        self._radio_lock = threading.Lock()
        self._leave_lock = threading.Lock()
        self._stopping = threading.Event()
        self._entry_thread: Optional[threading.Thread] = None
        self._stop_listen = threading.Event()
        self._cancel_job = threading.Event()
        self._threads: list[threading.Thread] = []
        self._watchdog = threading.Thread(target=self._watchdog_loop, name="gdfu-watchdog", daemon=True)
        self._watchdog.start()

    # -- bookkeeping ------------------------------------------------------

    def _log(self, text: str, level: str = "info") -> None:
        self.logs.append({"t": time.time(), "level": level, "msg": text})
        getattr(log, level if level in ("info", "warning", "error") else "info")(text)

    def touch(self) -> None:
        self.last_activity = time.time()

    def _set_mode(self, mode: str) -> None:
        self.mode = mode
        self.on_change()

    def _spawn(self, fn, name):
        t = threading.Thread(target=fn, name=name, daemon=True)
        self._threads.append(t)
        t.start()
        return t

    @property
    def idle_timeout_s(self) -> float:
        return max(1.0, float(self.settings.get("idle_timeout_minutes", 10))) * 60

    @property
    def max_session_s(self) -> float:
        return max(5.0, float(self.settings.get("max_session_minutes", 60))) * 60

    def deadline(self) -> Optional[float]:
        if self.mode not in ("ready", "flashing") or self.entered_at is None:
            return None
        return min(self.last_activity + self.idle_timeout_s, self.entered_at + self.max_session_s)

    @property
    def modem(self) -> bool:
        return isinstance(self.radio, LeasedModem)

    @property
    def profile(self) -> int:
        # The modem preset belongs to this lease, not to the next native radio.
        return MODEM_PROFILE if self.modem else self._native_profile

    def _configure_radio(self) -> None:
        self.radio.configure(p.PROFILES[self.profile]["freq_hz"], None if self.modem else self.tx_power)

    def status(self) -> dict:
        now = time.time()
        with self._lock:
            lease = self.takeover.load() or {}
            targets = [
                {
                    **t,
                    "id": p.format_target_id(t["target_id"]),
                    "board": p.board_label(t["board_id"]),
                    "age_s": round(now - t["last_seen"], 1),
                    "stale": now - t["last_seen"] > TARGET_STALE_S,
                }
                for t in sorted(self.targets.values(), key=lambda r: -r["last_seen"])
            ]
            return {
                "mode": self.mode,
                "error": self.error,
                "profile": self.profile,
                "profiles": list(p.PROFILES.values()),
                "modem": self.modem,
                "radio_id": lease.get("radio_id"),
                "radio_type": lease.get("hardware", {}).get("radio_type"),
                "pause_all": lease.get("pause_all", True) if lease.get("hardware") else None,
                "mesh_frequency_hz": lease.get("frequency_hz"),
                "rearm_us": getattr(self.radio, "rearm_us", None),
                "tx_power": None if self.modem else self.tx_power,
                "default_tx_power": self.default_tx_power,
                "tx_power_range": [p.TX_POWER_MIN, p.TX_POWER_MAX],
                "entered_at": self.entered_at,
                "deadline": self.deadline(),
                "idle_timeout_s": self.idle_timeout_s,
                "hard_deadline": (self.entered_at + self.max_session_s) if self.entered_at and self.mode in ("ready", "flashing") else None,
                "takeover": {
                    "phase": lease.get("phase", "off"),
                    "note": self.takeover.status_note,
                },
                "simulate": bool(self.settings.get("simulate")),
                "targets": targets,
                "job": dict(self.job) if self.job else None,
                "log": list(self.logs)[-80:],
                "now": now,
            }

    # -- mode -------------------------------------------------------------

    def enter(self, bearer: str, profile: Optional[int] = None, tx_power: Optional[int] = None,
              radio_id: Optional[str] = None, pause_all: bool = False, *, expected=None) -> None:
        with self._lock:
            if self._stopping.is_set():
                raise TakeoverError("Plugin is stopping")
            if self.mode != "off":
                raise TakeoverError(f"GDFU mode is already {self.mode}")
            settings = self._validated_settings(profile, tx_power)
            self.error = None
            self._set_mode("entering")
            self._entry_thread = self._spawn(
                lambda: self._enter(bearer, profile=profile, tx_power=tx_power, radio_id=radio_id,
                                    pause_all=pause_all, expected=expected, settings=settings), "gdfu-enter"
            )

    def _enter(self, bearer: Optional[str], resume_state=None, profile=None, tx_power=None,
               radio_id=None, pause_all=False, expected=None, settings=None) -> None:
        try:
            if self.settings.get("simulate"):
                hw = {"radio_type": "simulated"}
                self._log("Simulation: the repeater's radio is not touched")
            elif resume_state is not None:
                hw = self.takeover.resume_entry(resume_state)
            else:
                if not bearer:
                    raise TakeoverError("Dashboard login required")
                hw = self.takeover.acquire(bearer, profile, tx_power, radio_id, pause_all, expected)
            if self._stopping.is_set():
                raise TakeoverError("Plugin stopped during radio acquisition")
            if hw.get("radio_type") in MODEM_TYPES:
                radio = LeasedModem(self.takeover)
            else:
                if settings is not None:
                    self._native_profile, self.tx_power = settings
                radio = self.radio_factory(hw)
            self.radio = radio  # Entry failures must close partially opened hardware too.
            radio.open()
            if self._stopping.is_set():
                raise TakeoverError("Plugin stopped while opening the radio")
            self._configure_radio()
            self.entered_at = time.time()
            with self._lock:
                if self._stopping.is_set():
                    raise TakeoverError("Plugin stopped during radio setup")
                self.touch()
                power = "modem-controlled power" if self.modem else f"{self.tx_power} dBm"
                self._log(
                    f"GDFU mode on: listening on {p.PROFILES[self.profile]['label']} ({power})."
                )
                self._stop_listen.clear()
                self._set_mode("ready")
                self._spawn(self._listen_loop, "gdfu-listen")
        except Exception as exc:  # noqa: BLE001 - every failure must end in "off"
            self.error = str(exc)
            self._log(f"Could not start GDFU mode: {exc}", "error")
            closed = self._close_radio()
            if not self.settings.get("simulate"):
                returned = closed and self.takeover.release(reason="entry failed", wait=not self._stopping.is_set())
            else:
                returned = closed
            self.entered_at = None
            self._set_mode("off" if returned else "leaving")

    def exit(self, reason: str = "requested", force: bool = False) -> None:
        # A transfer that has just ended is still tidying up (re-tuning to listen) for a
        # moment before the mode drops back to "ready"; wait for that instead of refusing.
        deadline = time.monotonic() + 3.0
        while (
            self.mode == "flashing"
            and (self.job or {}).get("state") in ("done", "unconfirmed", "failed", "cancelled")
            and time.monotonic() < deadline
        ):
            time.sleep(0.02)
        with self._lock:
            if self.mode == "flashing" and not force:
                raise TakeoverError("a transfer is running; cancel it first")
            if self.mode in ("off", "leaving"):
                return
            if self.mode == "entering":
                raise TakeoverError("GDFU mode is still starting; wait for it")
            self._set_mode("leaving")
        self._spawn(lambda: self._leave(reason), "gdfu-leave")

    def _leave(self, reason: str, wait: bool = True) -> None:
        if not self._leave_lock.acquire(blocking=False):
            return
        try:
            self._leave_locked(reason, wait)
        finally:
            self._leave_lock.release()

    def _leave_locked(self, reason: str, wait: bool) -> None:
        self._cancel_job.set()
        self._stop_listen.set()
        if self.radio is not None:
            try:
                self.radio.cancel()
            except Exception:  # noqa: BLE001
                pass
        for t in list(self._threads):
            if t is not threading.current_thread() and t.name in ("gdfu-listen", "gdfu-flash"):
                t.join(timeout=15 if wait else 1.5)
        self._threads = [t for t in self._threads if t.is_alive()]
        closed = self._close_radio()
        self._log(f"GDFU mode ending ({reason})")
        if not self.settings.get("simulate"):
            returned = closed and self.takeover.release(reason=reason, wait=wait)
        else:
            returned = closed
        self.entered_at = None
        with self._lock:
            self.targets.clear()
        self._set_mode("off" if returned else "leaving")

    def _close_radio(self) -> bool:
        radio = self.radio
        if radio is not None:
            with self._radio_lock:
                try:
                    radio.close()
                except Exception:  # noqa: BLE001
                    log.warning("radio close failed", exc_info=True)
                    return False
            self.radio = None
        return True

    def shutdown(self) -> None:
        """SIGTERM: close the radio before returning the lease."""
        with self._lock:
            self._stopping.set()
            if self.mode == "off":
                return
            self._set_mode("leaving")
            entry = self._entry_thread
        # The entry worker owns any partially opened handle. Never claim it
        # closed while open() or the lease request could still complete.
        if entry is not None and entry.is_alive():
            entry.join(timeout=2)
            if entry.is_alive():
                self._log("Entry still in progress. Repeater must fence this process.", "warning")
                if not self.settings.get("simulate"):
                    self.takeover.retire_on_stop()
                return
        if self.mode != "off":
            self._leave("plugin stopping", wait=False)
            if self.mode != "off" and not self.settings.get("simulate"):
                self.takeover.retire_on_stop()

    def recover(self) -> None:
        """At start-up, finish whatever an earlier process left half done."""
        if self.settings.get("simulate"):
            return
        state = self.takeover.load()
        if not state:
            return
        if state.get("phase") == "fencing":
            self._log("Radio recovery will be checked when the dashboard connects")
            return
        if state.get("method") != "lease" or not state.get("token"):
            self.error = "Unfinished legacy or unreadable handover. Check the radio and temporary token before upgrading."
            self._log(self.error, "error")
            return
        phase = state.get("phase")
        age = time.time() - float(state.get("started_at") or 0)
        # Never reset TX tags or resume a transfer on an old modem lease.
        modem = state.get("hardware", {}).get("radio_type") in MODEM_TYPES
        if phase == "entering" and age < ENTRY_RESUME_WINDOW_S and not modem:
            self._log("Recovering an interrupted radio lease")
            self._set_mode("entering")
            self._entry_thread = self._spawn(lambda: self._enter(None, resume_state=state), "gdfu-enter")
            return
        self._log(f"Recovering an unfinished GDFU session ({phase})")
        self._set_mode("leaving")
        # Share the normal leave lock and watchdog, not a second retry loop.
        self._spawn(lambda: self._leave("plugin recovery"), "gdfu-recover")

    def _validated_settings(self, profile, tx_power) -> tuple[int, int]:
        profile = self._native_profile if profile is None else int(profile)
        tx_power = self.tx_power if tx_power is None else int(tx_power)
        if profile not in p.PROFILES:
            raise ValueError("unknown profile")
        if not p.TX_POWER_MIN <= tx_power <= p.TX_POWER_MAX:
            raise ValueError(f"TX power must be {p.TX_POWER_MIN}-{p.TX_POWER_MAX} dBm")
        return profile, tx_power

    def update_settings(self, profile=None, tx_power=None) -> None:
        with self._lock:
            if self.mode == "flashing":
                raise TakeoverError("a transfer is running")
            if self.mode in ("entering", "leaving") or self.modem:
                raise TakeoverError("Cannot change settings during handover or a fixed modem lease")
            old_profile = self.profile
            self._native_profile, self.tx_power = self._validated_settings(profile, tx_power)
            if self.mode == "ready" and self.radio is not None:
                with self._radio_lock:
                    self._configure_radio()
                if self.profile != old_profile:
                    self.targets.clear()
                self._log(f"Now on {p.PROFILES[self.profile]['label']} at {self.tx_power} dBm")
            self.on_change()

    # -- listening --------------------------------------------------------

    def _listen_loop(self) -> None:
        faults = 0
        while not self._stop_listen.is_set():
            if self.mode != "ready" or self.radio is None:
                time.sleep(0.1)
                continue
            try:
                with self._radio_lock:
                    if self.mode != "ready" or self.radio is None:
                        continue
                    got = self.radio.recv(LISTEN_SLICE_S, want_rssi=True)
                faults = 0
            except (RadioError, OSError) as exc:
                if self.modem:
                    if self.mode not in ("off", "leaving"):
                        self.error = f"Modem discovery stopped: {exc}"
                        self._log(self.error, "error")
                        self.exit("modem receive failed", force=True)
                    return
                faults += 1
                if faults in (1, 10):
                    self._log(f"Radio fault while listening: {exc}", "warning")
                if faults % 3 == 0:
                    try:
                        with self._radio_lock:
                            self._configure_radio()
                    except Exception:  # noqa: BLE001
                        pass
                time.sleep(0.5)
                continue
            if not got:
                continue
            raw, rssi = got
            try:
                f = p.decode(raw)
            except p.FrameError:
                continue
            if f.type == p.BEACON and f.target_id and (not self.modem or f.profile == self.profile):
                self._note_beacon(f, rssi)

    def _note_beacon(self, f: p.Frame, rssi) -> None:
        now = time.time()
        board = f.payload[0] if f.payload else 0
        with self._lock:
            row = self.targets.get(f.target_id)
            if row is None:
                row = self.targets[f.target_id] = {
                    "target_id": f.target_id,
                    "first_seen": now,
                    "count": 0,
                    "best_rssi": rssi,
                }
                self._log(
                    f"Heard GDFU target {p.format_target_id(f.target_id)} ({p.board_label(board)})"
                    + (f" at {rssi:.0f} dBm" if rssi is not None else "")
                )
            row.update(board_id=board, profile=f.profile, rssi=rssi, last_seen=now)
            row["count"] += 1
            if rssi is not None and (row.get("best_rssi") is None or rssi > row["best_rssi"]):
                row["best_rssi"] = rssi
        self.on_change()

    def clear_targets(self) -> None:
        with self._lock:
            self.targets.clear()

    # -- flashing ---------------------------------------------------------

    def flash(self, target_id: int, pkg: FirmwarePackage, firmware_id: str = "") -> None:
        with self._lock:
            if self.mode != "ready":
                raise TakeoverError("enter GDFU mode first" if self.mode == "off" else f"GDFU mode is {self.mode}")
            # Freeze the remote request for this job. Native radios keep both ends paired.
            power = self.default_tx_power if self.modem else self.tx_power
            if self.modem and (type(power) is not int or not p.TX_POWER_MIN <= power <= p.TX_POWER_MAX):
                raise ValueError(f"Target TX power must be an integer from {p.TX_POWER_MIN} to {p.TX_POWER_MAX} dBm")
            self._cancel_job.clear()
            self.job = {
                "state": "starting",
                "target_id": p.format_target_id(target_id),
                "firmware": pkg.name,
                "firmware_id": firmware_id,
                "kind": pkg.kind,
                "sent": 0,
                "total": len(pkg.image),
                "percent": 0,
                "bytes_per_s": 0,
                "resends": 0,
                "frames": 0,
                "lost_frames": 0,
                "ack_rssi": None,
                "ack_rssi_min": None,
                "crc_errors": 0,
                "started_at": time.time(),
                "finished_at": None,
                "error": None,
            }
            if self.modem:
                self.job.update(modem_busy_retries=0, last_modem_busy=None, target_tx_power=power)
            self._set_mode("flashing")
        self._spawn(lambda: self._flash(target_id, pkg, power), "gdfu-flash")

    def cancel(self) -> None:
        with self._lock:
            if self.mode != "flashing":
                return
            self._cancel_job.set()
            if self.radio is not None:
                self.radio.cancel()

    def _job(self, **kw) -> None:
        with self._lock:
            if self.job is not None:
                self.job.update(kw)
        self.on_change()

    def _flash(self, target_id: int, pkg: FirmwarePackage, target_power: int) -> None:
        session = _Session(self, target_id, target_power)
        try:
            with self._radio_lock:
                # A known chip state, as GDFU Updater does before every session.
                self._configure_radio()
                session.run(pkg)
            self._job(state="done", finished_at=time.time(), percent=100)
            self._log(f"FINISH acknowledged: {p.format_target_id(target_id)} is booting {pkg.name}")
            with self._lock:
                self.targets.pop(target_id, None)  # its beacon predates the new image
        except FinishUnconfirmed as exc:
            self._job(state="unconfirmed", finished_at=time.time(), percent=100, error=str(exc))
            self._log(str(exc), "warning")
            with self._lock:
                self.targets.pop(target_id, None)
        except Cancelled:
            self._job(state="cancelled", finished_at=time.time())
            self._log("Transfer cancelled", "warning")
        except Exception as exc:  # noqa: BLE001
            if self.modem and self._cancel_job.is_set():
                self._job(state="cancelled", finished_at=time.time())
                self._log("Modem transfer cancelled", "warning")
            else:
                self._job(state="failed", finished_at=time.time(), error=str(exc))
                self._log(f"Transfer failed: {exc}", "error")
        finally:
            if isinstance(session.radio, LeasedModem) and self.job:
                self._log(f"Transfer {self.job['state']}: RF resends: {self.job['resends']}; "
                          f"modem busy retries: {self.job['modem_busy_retries']}")
            self.touch()
            with self._lock:
                if self.mode == "flashing":
                    failed = (self.job or {}).get("state") == "failed"
                    if self.modem and (self._cancel_job.is_set() or failed):
                        self._set_mode("leaving")
                        self._spawn(lambda: self._leave("modem transfer stopped"), "gdfu-leave")
                    else:
                        try:
                            with self._radio_lock:
                                self._configure_radio()
                        except Exception:  # noqa: BLE001
                            pass
                        self._set_mode("ready")

    # -- watchdog ---------------------------------------------------------

    def _renew_lease(self) -> None:
        try:
            self.takeover.renew()
        except (TakeoverError, OSError) as exc:
            self.error = "Radio lease renewal failed; returning the radio"
            self._log(f"{self.error}: {exc}", "error")
            self._set_mode("leaving")
            self._leave("lease lost", wait=False)

    def _watchdog_loop(self) -> None:
        renew_at = 0.0
        retry_at = 0.0
        while not self._stopping.wait(1.0):
            try:
                if self.mode == "ready":
                    now = time.time()
                    if now - self.last_activity > self.idle_timeout_s:
                        self._log("Nobody has had the GDFU page open; ending GDFU mode", "warning")
                        self.exit("idle timeout")
                    elif self.entered_at and now - self.entered_at > self.max_session_s:
                        self._log("GDFU mode reached its maximum length; ending it", "warning")
                        self.exit("maximum session length")
                if self.mode in ("ready", "flashing") and time.monotonic() > renew_at:
                    renew_at = time.monotonic() + 30
                    if not self.settings.get("simulate"):
                        self._renew_lease()
                if self.mode == "leaving" and not self._stopping.is_set() and time.monotonic() >= retry_at:
                    retry_at = time.monotonic() + 5
                    self._leave("retry radio return", wait=False)
            except Exception:  # noqa: BLE001
                log.debug("watchdog", exc_info=True)


class _Session:
    """One stop-and-wait transfer, as GDFU Updater's transport_gdfu.c runs it."""

    def __init__(self, engine: GdfuEngine, target_id: int, target_power: int):
        self.e = engine
        self.radio = engine.radio
        self.target_id = target_id
        self.profile = engine.profile
        self.target_power = target_power
        self.session_id = 0
        while self.session_id == 0:
            self.session_id = secrets.randbits(64)
        self.seq = 0
        self.answered_at = 0.0
        self.reply_rssi = None
        self.crc_base = getattr(self.radio, "crc_errors", 0)

    def _check(self) -> None:
        if self.e._cancel_job.is_set():
            raise Cancelled()

    def frame(self, ptype: int, offset: int = 0, payload: bytes = b"") -> p.Frame:
        f = p.Frame(
            ptype,
            profile=self.profile,
            target_id=self.target_id,
            session_id=self.session_id,
            sequence=self.seq,
            offset=offset,
            payload=payload,
        )
        self.seq += 1
        return f

    def _receive_reply(self, f: p.Frame, timeout_s: float) -> Optional[p.Frame]:
        until = time.monotonic() + timeout_s
        while True:
            self._check()
            left = until - time.monotonic()
            if left <= 0:
                return None
            got = self.radio.recv(min(left, 0.2), want_rssi=True)
            if not got:
                continue
            try:
                r = p.decode(got[0])
            except p.FrameError:
                continue
            if (
                r.type in (p.ACK, p.NACK)
                and (not self.e.modem or r.profile == f.profile)
                and r.target_id == f.target_id
                and r.session_id == f.session_id
                and r.sequence == f.sequence
            ):
                self.reply_rssi = got[1] if len(got) > 1 else None
                return r

    def _link_stats(self, first_try: bool) -> dict:
        """Per-frame link statistics for the job: loss, answer strength, garbled frames."""
        job = self.e.job or {}
        upd = {
            "frames": job.get("frames", 0) + 1,
            "lost_frames": job.get("lost_frames", 0) + (0 if first_try else 1),
            "crc_errors": self.crc_errors(),
        }
        rssi = self.reply_rssi
        if rssi is not None:
            prev = job.get("ack_rssi")
            # Smoothed over roughly the last ten answers.
            upd["ack_rssi"] = round(rssi if prev is None else prev * 0.9 + rssi * 0.1, 1)
            low = job.get("ack_rssi_min")
            upd["ack_rssi_min"] = round(rssi if low is None else min(low, rssi), 1)
        return upd

    def crc_errors(self) -> int:
        """Frames heard with a bad CRC since this session began (garbled, not missing)."""
        return max(0, getattr(self.radio, "crc_errors", 0) - self.crc_base)

    def _link_summary(self, elapsed: float, total: int) -> str:
        job = self.e.job or {}
        frames, lost = job.get("frames", 0), job.get("lost_frames", 0)
        text = f"Image sent: {total} bytes in {elapsed:.1f} s ({int(total / max(elapsed, 1e-3))} B/s)"
        if frames:
            text += f"; {lost} of {frames} frames ({lost * 100 / frames:.2f}%) needed a resend"
        if job.get("ack_rssi") is not None:
            text += f"; answers at {job['ack_rssi']:.0f} dBm (weakest {job['ack_rssi_min']:.0f})"
        if job.get("crc_errors"):
            text += f"; {job['crc_errors']} garbled frames heard"
        return text

    def _link_note(self) -> str:
        bits = []
        if self.reply_rssi is not None:
            bits.append(f"last answer at {self.reply_rssi:.0f} dBm")
        bad = self.crc_errors()
        if bad:
            bits.append(f"{bad} garbled frame{'s' if bad != 1 else ''} heard so far")
        return f" ({'; '.join(bits)})" if bits else ""

    def _check_retry_window(self, delay: float = 0) -> None:
        self._check()
        e = self.e
        if e._stopping.is_set() or e.mode != "flashing" or e.radio is not self.radio:
            raise Cancelled()
        # Local refusals aren't contact with the target. Neither they nor
        # target ACK resends reset this bound. Page idle only applies in ready.
        if (e.entered_at is None or time.time() + delay >= e.entered_at + e.max_session_s
                or time.monotonic() + delay >= self.answered_at + p.SESSION_TIMEOUT_MS / 1000):
            raise RadioError("Session deadline prevents modem busy retry")

    def _wait_busy(self, exc: ModemBusy, f: p.Frame, image_offset: Optional[int], retries: int) -> None:
        job = self.e.job
        detail = {
            "code": exc.code, "status": exc.status, "tag": exc.tag,
            "frame": f.type_name, "sequence": f.sequence, "offset": f.offset,
            "image_offset": image_offset, "sent": job["sent"], "total": job["total"],
            "percent": job["percent"], "frame_retries": retries,
        }
        self.e._job(last_modem_busy=detail)
        note = (f"{exc}; {f.type_name} seq={f.sequence} offset={f.offset}"
                f" image_offset={image_offset if image_offset is not None else 'n/a'}; "
                f"{job['sent']}/{job['total']} bytes ACKed ({job['percent']}%)")
        # Initialization is DATA too. Only the image loop opts in explicitly.
        if not self.e.modem or image_offset is None or f.type != p.DATA or f.offset == 0:
            raise RadioError(f"{note}; no busy retry for this frame") from exc
        limit = len(MODEM_BUSY_BACKOFF_S)
        if retries >= limit:
            raise RadioError(f"{note}; modem busy retry budget exhausted ({limit}/{limit})") from exc
        delay = MODEM_BUSY_BACKOFF_S[retries]
        self.e._log(f"{note}; retry {retries + 1}/{limit} in {delay * 1000:.0f} ms", "warning")
        self._check_retry_window(delay)
        if self.e._cancel_job.wait(delay):
            raise Cancelled()
        self._check_retry_window()
        self.radio.check_retry()
        self._check_retry_window()
        self.e._job(modem_busy_retries=job["modem_busy_retries"] + 1)

    def exchange(self, f: p.Frame, timeout_ms: int = 0, tries: int = 1, waits_ms: Optional[list] = None,
                 *, image_offset: Optional[int] = None) -> int:
        """0 on ACK, the NACK code (>0), or -1 after every try timed out.

        Each try waits timeout_ms for the answer, or the matching entry of
        waits_ms when given (a backoff schedule; its length is the try count).
        self.tries is how many sends this frame took.
        """
        waits = list(waits_ms) if waits_ms else [timeout_ms] * tries
        wait = self.answered_at + p.TARGET_TURNAROUND_MS / 1000 - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        waited, logged = 0, False
        packet = f.encode()
        busy_retries = 0
        for attempt, w in enumerate(waits):
            self.tries = attempt + 1
            while True:
                self._check()
                try:
                    self.radio.send(packet)  # Same GDFU bytes, fresh tag on every modem request.
                    break
                except ModemBusy as exc:
                    self._wait_busy(exc, f, image_offset, busy_retries)
                    busy_retries += 1
            # A scheduled resend refused by the modem never went on air.
            if attempt and self.e.job is not None:
                self.e.job["resends"] += 1
            r = self._receive_reply(f, w / 1000)
            if r is not None:
                self.answered_at = time.monotonic()
                self.reply = r
                return 0 if r.type == p.ACK else max(1, r.offset)
            waited += w
            last = attempt == len(waits) - 1
            # Quick resends are routine on a lossy link; say so only once a frame
            # has gone unanswered for a while (or at once, for the slow kinds).
            if not logged and not last and waited >= min(400, max(waits)):
                logged = True
                self.e._log(
                    f"No answer to {f.type_name} seq {f.sequence} after {waited} ms; resending{self._link_note()}",
                    "warning",
                )
        return -1

    def run(self, pkg: FirmwarePackage) -> None:
        e, started = self.e, False
        try:
            # START: the target erases before it answers.
            e._job(state="erasing")
            start = self.frame(p.START, payload=p.start_payload(pkg.mode, pkg.sd_size, pkg.bl_size, pkg.app_size))
            start_ms = p.start_ack_timeout_ms(len(pkg.image))
            e._log(
                f"START to {p.format_target_id(self.target_id)}: {pkg.kind}, {len(pkg.image)} bytes; "
                f"the target erases before it answers (allowing {start_ms / 1000:.0f} s)"
            )
            busy_until = time.monotonic() + p.SESSION_TIMEOUT_MS / 1000 + 5
            while True:
                rc = self.exchange(start, start_ms, p.MAX_RETRIES)
                if rc != p.NACK_BUSY or time.monotonic() > busy_until:
                    break
                e._log("Target is busy with an earlier session; waiting for it to time out", "warning")
                for _ in range(50):
                    self._check()
                    time.sleep(0.1)
            if rc < 0:
                raise RuntimeError("no answer to START: is the target in range, in its bootloader, on this profile?")
            if rc > 0:
                raise RuntimeError(f"START refused: {p.nack_text(rc)}")
            started = True

            # This GDFU command controls the remote bootloader, not the modem.
            if e.modem:
                e._log(f"Requesting target TX power: {self.target_power} dBm for this transfer")
            rc = self.exchange(
                self.frame(p.SET_TX_POWER, payload=bytes([self.target_power])), p.CONTROL_TIMEOUT_MS, p.MAX_RETRIES
            )
            if rc != 0:
                raise RuntimeError(f"SET_TX_POWER {self.target_power} dBm: {p.nack_text(rc) if rc > 0 else 'no answer'}")

            # Init packet, whole, at offset 0.
            e._job(state="uploading")
            rc = self.exchange(self.frame(p.DATA, 0, pkg.dat), p.DATA_RESEND_MS, p.DATA_TRIES)
            if rc != 0 or self.reply.offset != len(pkg.dat):
                raise RuntimeError(
                    "init packet: "
                    + (p.nack_text(rc) if rc > 0 else "no answer" if rc < 0 else "target confirmed the wrong offset")
                )

            total, sent, t0 = len(pkg.image), 0, time.monotonic()
            while sent < total:
                length = p.data_chunk_len(total - sent)
                chunk = pkg.image[sent : sent + length]
                chunk += b"\xff" * (length - len(chunk))
                f = self.frame(p.DATA, len(pkg.dat) + sent, chunk)
                rc = self.exchange(f, waits_ms=p.data_resend_schedule_ms(), image_offset=sent)
                link = self._link_stats(first_try=self.tries == 1)
                if rc != 0:
                    raise RuntimeError(f"image @{sent}: " + (p.nack_text(rc) if rc > 0 else "no answer after every retry"))
                if self.reply.offset != f.offset + length:
                    raise RuntimeError(f"target confirmed offset {self.reply.offset}, expected {f.offset + length}")
                sent = min(total, sent + length)
                elapsed = max(1e-3, time.monotonic() - t0)
                e._job(sent=sent, percent=int(sent * 100 / total), bytes_per_s=int(sent / elapsed), **link)
            e._log(self._link_summary(time.monotonic() - t0, total))

            e._job(state="validating")
            rc = self.exchange(self.frame(p.FINISH), p.FINISH_ACK_TIMEOUT_MS, p.MAX_RETRIES)
            if rc == 0:
                started = False  # the target has rebooted: nothing to abort
                return
            if rc in (p.NACK_IMAGE_CRC, p.NACK_IMAGE_META, p.NACK_NOT_GFSK_BOOTLOADER):
                started = False  # the target has already recovered
            if rc < 0 and self._bootloader_gone():
                # Every byte was confirmed and FINISH went unanswered. A target that
                # activated the image ACKs and reboots at once, so a lost ACK looks
                # exactly like this; its bootloader beacon not coming back says it booted.
                started = False
                raise FinishUnconfirmed(
                    "FINISH was not acknowledged, but the target stopped beaconing: "
                    "it most likely booted the new firmware. Check the node."
                )
            raise RuntimeError(f"FINISH: {p.nack_text(rc) if rc > 0 else 'no answer'}")
        finally:
            # A cancelled or ambiguous modem request may already be on air.
            # Fence the lease rather than sending another packet (even ABORT).
            if started and not isinstance(self.radio, LeasedModem):
                self._abort()

    def _bootloader_gone(self) -> bool:
        """Listen for the target's bootloader beacon; True if it stays silent."""
        self.e._job(state="checking")
        self.e._log("No answer to FINISH; listening for the target's bootloader beacon", "warning")
        # A target that never heard FINISH keeps its session open and only starts
        # beaconing again once that session times out, so listen past that point.
        now = time.monotonic()
        until = max(now + FINISH_PROBE_S, self.answered_at + p.SESSION_TIMEOUT_MS / 1000 + FINISH_PROBE_S)
        while time.monotonic() < until:
            self._check()
            got = self.radio.recv(min(0.2, max(0.0, until - time.monotonic())))
            if not got:
                continue
            try:
                r = p.decode(got[0])
            except p.FrameError:
                continue
            if r.type == p.BEACON and r.target_id == self.target_id:
                return False
        return True

    def _abort(self) -> None:
        """Best effort, so the target need not wait out its 30 s session timeout."""
        try:
            self.e._cancel_job.clear()
            self.radio.send(self.frame(p.ABORT).encode())
            self.e._log("Sent ABORT; the target returns to its bootloader with no application", "warning")
        except Exception:  # noqa: BLE001
            pass
