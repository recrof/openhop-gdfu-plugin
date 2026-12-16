"""Taking the SX1262 from the repeater, and always giving it back.

openHop plugins run in their own process and stock openHop has no API for
lending a radio to one. Two methods:

restart (works on stock openHop 1.1.x)
    Save the repeater's radio_type, set it to none through /api/config_import,
    restart the repeater (it comes back with its dashboard and API but without
    touching SPI/GPIO), use the chip, then put radio_type back and restart.

lease (needs the proposed /api/radio_lease endpoints, docs/radio-lease-proposal.md)
    The repeater suspends the mesh and closes the chip in-process, with a TTL
    it enforces itself; no restart either way. Picked automatically when the
    repeater offers it.

Giving the radio back must survive anything that can happen to this process,
so every phase is written to data/takeover.json before it is acted on, and a
fresh start of the plugin finishes whatever an earlier one left half done.
Unattended restores (idle timeout, crash recovery, SIGTERM) use a temporary
API token created at entry and revoked when the radio is back.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
import urllib.error
import urllib.request
from typing import Callable, Optional

from .radio import hardware_summary

log = logging.getLogger("gdfu.takeover")

TOKEN_NAME = "GDFU Updater (temporary, revoked when the radio is returned)"
RESTART_WAIT_S = 120
RESTART_SETTLE_S = 2.0  # the restart is scheduled, not immediate
POLL_S = 1.5
# An entry older than this, found at start-up, is abandoned rather than resumed.
ENTRY_RESUME_WINDOW_S = 300


class TakeoverError(RuntimeError):
    pass


class RepeaterClient:
    def __init__(self, base_url: str, timeout: float = 10.0):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def request(
        self,
        method: str,
        path: str,
        body=None,
        bearer: Optional[str] = None,
        api_key: Optional[str] = None,
        timeout: Optional[float] = None,
    ) -> tuple[int, dict]:
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        if bearer:
            headers["Authorization"] = f"Bearer {bearer}"
        if api_key:
            headers["X-API-Key"] = api_key
        req = urllib.request.Request(self.base_url + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as resp:  # nosec B310
                raw = resp.read()
                status = resp.status
        except urllib.error.HTTPError as exc:
            raw = exc.read() or b""
            status = exc.code
        try:
            payload = json.loads(raw.decode() or "{}")
        except (ValueError, UnicodeDecodeError):
            payload = {"raw": raw[:200].decode(errors="replace")}
        if not isinstance(payload, dict):
            payload = {"data": payload}
        return status, payload

    def ok(self, method, path, **kw) -> dict:
        status, payload = self.request(method, path, **kw)
        if status >= 400 or payload.get("success") is False:
            raise TakeoverError(f"{method} {path}: HTTP {status} {payload.get('error') or ''}".strip())
        return payload


def _data(payload: dict) -> dict:
    inner = payload.get("data")
    return inner if isinstance(inner, dict) else payload


def hardware_from_config(cfg: dict) -> dict:
    return {
        "radio_type": cfg.get("radio_type"),
        "sx1262": cfg.get("sx1262"),
        "ch341": cfg.get("ch341"),
        "radio": cfg.get("radio"),
        "radios": cfg.get("radios"),
    }


class Takeover:
    """Persisted state machine: off -> entering -> active -> restoring -> off."""

    def __init__(self, data_dir: str, client: RepeaterClient, method: str = "auto"):
        self.path = os.path.join(data_dir, "takeover.json")
        self.client = client
        self.method_pref = method
        self._lock = threading.RLock()
        self.status_note = ""
        self.on_note: Optional[Callable[[str], None]] = None

    # -- persistence ------------------------------------------------------

    def load(self) -> Optional[dict]:
        try:
            with open(self.path, encoding="utf-8") as fh:
                state = json.load(fh)
            return state if isinstance(state, dict) else None
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            log.error("takeover.json unreadable; treating it as an interrupted session")
            return {"phase": "active", "method": "restart", "corrupt": True}

    def _save(self, state: dict) -> None:
        tmp = self.path + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(state, fh)
        os.replace(tmp, self.path)

    def _clear(self) -> None:
        try:
            os.remove(self.path)
        except FileNotFoundError:
            pass

    def _note(self, text: str) -> None:
        self.status_note = text
        log.info(text)
        if self.on_note:
            self.on_note(text)

    @property
    def phase(self) -> str:
        state = self.load()
        return state.get("phase", "off") if state else "off"

    # -- discovery --------------------------------------------------------

    def inspect(self, bearer: str) -> dict:
        """The repeater's radio as GDFU sees it, and the method that would be used."""
        if self.method_pref != "restart":
            status, payload = self.client.request("GET", "/api/radio_lease", bearer=bearer)
            if status == 200 and payload.get("success") is not False:
                data = _data(payload)
                if data.get("protocol_version") != 2:
                    raise TakeoverError("Update the repeater for radio lease protocol 2")
                if data.get("supported") is not True:
                    raise TakeoverError(data.get("reason") or "This radio cannot be leased")
                hw = data.get("hardware")
                if not isinstance(hw, dict):
                    raise TakeoverError("The repeater did not return hardware capabilities")
                return {"hardware": hw, "summary": hardware_summary(hw), "method": "lease"}
            if status != 404 or self.method_pref == "lease":
                raise TakeoverError("The radio lease API is unavailable; no restart handover attempted")
        payload = self.client.ok("GET", "/api/config_export", bearer=bearer)
        cfg = _data(payload).get("config") or {}
        hw = hardware_from_config(cfg)
        return {"hardware": hw, "summary": hardware_summary(hw), "method": "restart"}

    # -- entry ------------------------------------------------------------

    def acquire(self, bearer: str) -> dict:
        """Take the radio. Returns the hardware config the plugin opens it with."""
        with self._lock:
            if self.load():
                raise TakeoverError("a previous GDFU session has not finished returning the radio")
            info = self.inspect(bearer)
            if not info["summary"]["supported"]:
                raise TakeoverError(info["summary"]["reason"])
            hw, method = info["hardware"], info["method"]
            created = self.client.ok("POST", "/api/auth/tokens", body={"name": TOKEN_NAME}, bearer=bearer)
            token, token_id = created.get("token"), created.get("token_id")
            if not token:
                raise TakeoverError("the repeater did not issue an API token")
            state = {
                "phase": "entering",
                "method": method,
                "original_radio_type": hw.get("radio_type"),
                "token": token,
                "token_id": token_id,
                "hardware": hw,
                "started_at": time.time(),
            }
            self._save(state)
            try:
                if method == "lease":
                    self._lease_acquire(state)
                else:
                    self._restart_acquire(state)
            except Exception as exc:
                self._note(f"Could not take the radio ({exc}); giving it back")
                self.release(reason="entry failed")
                raise
            state["phase"] = "active"
            state["active_at"] = time.time()
            self._save(state)
            return state["hardware"]

    def _restart_acquire(self, state: dict) -> None:
        key = state["token"]
        self._note("Switching the repeater's radio off (radio_type: none)")
        self.client.ok("POST", "/api/config_import", body={"config": {"radio_type": "none"}}, api_key=key)
        self._note("Restarting the repeater without its radio")
        self.client.ok("POST", "/api/restart_service", body={}, api_key=key)
        self._wait_radio_status(key, {"disabled"}, "the repeater to come back without its radio")

    def resume_entry(self, state: dict) -> dict:
        """Finish an entry an earlier process started (Docker restarts the container)."""
        with self._lock:
            if state.get("method") == "restart":
                self._wait_radio_status(state["token"], {"disabled"}, "the repeater to come back without its radio")
            else:
                lease = _data(self.client.ok("GET", "/api/radio_lease", api_key=state["token"]))
                if (lease.get("protocol_version") != 2 or lease.get("state") != "leased"
                        or lease.get("holder") != "gdfu.updater" or not lease.get("lease_id")):
                    raise TakeoverError("The original radio lease is no longer available")
                # Renew before opening hardware: status alone may describe an expired TTL.
                self.client.ok("POST", "/api/radio_lease/renew",
                               body={"lease_id": lease["lease_id"], "ttl_s": 120},
                               api_key=state["token"])
                state["lease_id"] = lease["lease_id"]
                state["hardware"] = lease["hardware"]
            state["phase"] = "active"
            state["active_at"] = time.time()
            self._save(state)
            return state["hardware"]

    def _wait_radio_status(self, key: str, wanted: set, what: str) -> None:
        deadline = time.monotonic() + RESTART_WAIT_S
        last = None
        time.sleep(RESTART_SETTLE_S)
        while time.monotonic() < deadline:
            try:
                status, payload = self.client.request("GET", "/api/stats", api_key=key, timeout=5)
                if status == 200:
                    last = _data(payload).get("radio_status")
                    if last in wanted:
                        return
            except OSError:
                last = "restarting"
            time.sleep(POLL_S)
        raise TakeoverError(f"timed out waiting for {what} (radio status: {last})")

    # -- lease (proposed upstream API) ------------------------------------

    def _lease_acquire(self, state: dict) -> None:
        self._note("Asking the repeater to lend its radio")
        payload = self.client.ok(
            "POST",
            "/api/radio_lease/acquire",
            body={"holder": "gdfu.updater", "ttl_s": 120, "confirm_mesh_suspend": True, "protocol_version": 2},
            api_key=state["token"], timeout=75,
        )
        lease = _data(payload)
        if not isinstance(lease.get("lease_id"), str) or not lease["lease_id"]:
            raise TakeoverError("The repeater did not confirm a radio lease")
        state["lease_id"] = lease.get("lease_id")
        if isinstance(lease.get("hardware"), dict):
            state["hardware"] = lease["hardware"]
        self._save(state)

    def renew(self) -> None:
        state = self.load()
        if not state or state.get("method") != "lease" or state.get("phase") != "active":
            return
        self.client.ok(
            "POST",
            "/api/radio_lease/renew",
            body={"lease_id": state.get("lease_id"), "ttl_s": 120},
            api_key=state["token"],
        )

    # -- return -----------------------------------------------------------

    def release(self, reason: str = "", wait: bool = True) -> bool:
        """Give the radio back. True when the repeater confirmed it has it again."""
        with self._lock:
            state = self.load()
            if not state:
                return True
            key = state.get("token")
            if state.get("phase") != "restoring":
                state["phase"] = "restoring"
                state["restore_reason"] = reason
                self._save(state)
            if not key:
                self._note("No API token saved: set radio_type back by hand in the dashboard")
                return False
            try:
                if state.get("method") == "lease":
                    confirmed = False
                    if not state.get("lease_id"):
                        status = _data(self.client.ok("GET", "/api/radio_lease", api_key=key))
                        if status.get("holder") == "gdfu.updater" and status.get("lease_id"):
                            state["lease_id"] = status["lease_id"]
                            self._save(state)
                    if state.get("lease_id"):
                        result = _data(self.client.ok(
                            "POST", "/api/radio_lease/release",
                            body={"lease_id": state["lease_id"], "radio_closed": True}, api_key=key, timeout=75
                        ))
                        confirmed = result.get("state") == "idle" and result.get("radio_status") == "ok"
                    elif status.get("state") == "idle":
                        stats = _data(self.client.ok("GET", "/api/stats", api_key=key))
                        confirmed = stats.get("radio_status") == "ok"
                    if not confirmed:
                        return False
                    wanted = {"ok"}
                else:
                    original = state.get("original_radio_type") or "sx1262"
                    if not state.get("restart_sent"):
                        self._note(f"Giving the radio back to the repeater (radio_type: {original})")
                        self.client.ok(
                            "POST", "/api/config_import", body={"config": {"radio_type": original}}, api_key=key
                        )
                        self.client.ok("POST", "/api/restart_service", body={}, api_key=key)
                        state["restart_sent"] = True
                        self._save(state)
                    wanted = {"ok", "degraded"}
                if not wait and not (state.get("method") == "lease" and confirmed):
                    return False
                if state.get("method") != "lease" or not confirmed:
                    self._wait_radio_status(key, wanted, "the repeater to take its radio back")
            except (TakeoverError, OSError) as exc:
                self._note(f"Returning the radio is not finished yet: {exc}")
                return False
            try:
                if state.get("token_id") is not None:
                    self.client.request("DELETE", f"/api/auth/tokens/{state['token_id']}", api_key=key)
            except OSError:
                log.warning("could not revoke the temporary API token", exc_info=True)
            self._clear()
            self._note("The repeater has its radio back")
            return True
