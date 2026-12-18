"""Borrow the SX1262 using openHop Repeater radio lease protocol 2.

Persist ownership before acquisition so recovery does not depend on a live
browser session. Never change the repeater configuration or restart its service.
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


class Takeover:
    """Persisted state machine: off -> entering -> active -> restoring -> revoking -> off."""

    def __init__(self, data_dir: str, client: RepeaterClient):
        self.path = os.path.join(data_dir, "takeover.json")
        self.client = client
        self._lock = threading.RLock()
        # The manager can stop us while acquire() is blocked in HTTP. Protect
        # the journal independently so shutdown never waits for that request.
        self._journal = threading.RLock()
        self._sealed = False
        self.status_note = ""
        self.check_absent_id: Optional[int] = None
        self.on_note: Optional[Callable[[str], None]] = None

    # -- persistence ------------------------------------------------------

    def load(self) -> Optional[dict]:
        try:
            with open(self.path, encoding="utf-8") as fh:
                state = json.load(fh)
            if not isinstance(state, dict) or not state:
                raise ValueError("invalid handover record")
            return state
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            log.error("takeover.json unreadable; treating it as an interrupted session")
            return {"phase": "unknown", "corrupt": True}

    def _save(self, state: dict) -> None:
        with self._journal:
            if self._sealed:
                raise TakeoverError("Handover abandoned during shutdown")
            self._write(state)

    def _write(self, state: dict) -> None:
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
        """Require protocol 2 before creating a token or touching the radio."""
        status, payload = self.client.request("GET", "/api/radio_lease", bearer=bearer)
        data = _data(payload)
        if status != 200 or payload.get("success") is False or data.get("protocol_version") != 2:
            raise TakeoverError(f"GDFU requires Repeater radio lease protocol 2 (HTTP {status})")
        if data.get("supported") is not True:
            raise TakeoverError(data.get("reason") or "This radio cannot be leased")
        if self.phase == "fencing":
            # The previous process could not acknowledge closure. Only the
            # host, not a timeout or a successful token DELETE, proves return.
            if data.get("state") != "idle" or _data(self.client.ok(
                "GET", "/api/stats", bearer=bearer
            )).get("radio_status") != "ok":
                raise TakeoverError("Waiting for Repeater to recover the previous radio lease")
            with self._lock:
                if self.phase == "fencing":
                    self._clear()
        hw = data.get("hardware")
        if not isinstance(hw, dict):
            raise TakeoverError("The repeater did not return hardware capabilities")
        return {"hardware": hw, "summary": hardware_summary(hw), "method": "lease"}

    # -- entry ------------------------------------------------------------

    def acquire(self, bearer: str) -> dict:
        """Take the radio. Returns the hardware config the plugin opens it with."""
        with self._lock:
            if self._sealed or self.phase not in ("off", "fencing"):
                raise TakeoverError("a previous GDFU session has not finished cleanup")
            info = self.inspect(bearer)
            if not info["summary"]["supported"]:
                raise TakeoverError(info["summary"]["reason"])
            hw = info["hardware"]
            created = self.client.ok("POST", "/api/auth/tokens", body={"name": TOKEN_NAME}, bearer=bearer)
            token, token_id = created.get("token"), created.get("token_id")
            if not token or type(token_id) is not int or token_id <= 0:
                raise TakeoverError("Repeater did not return a usable token and ID; check API tokens")
            state = {
                "phase": "entering",
                "method": "lease",
                "token": token,
                "token_id": token_id,
                "hardware": hw,
                "started_at": time.time(),
            }
            try:
                self._save(state)
            except (OSError, TakeoverError):
                # No lease requested yet. Do not strand a credential on a full disk.
                if not self._revoke(state):
                    self._note("Cannot save or revoke the temporary token; revoke it in Repeater")
                raise
            try:
                self._lease_acquire(state)
            except Exception as exc:
                self._note(f"Could not take the radio ({exc}); giving it back")
                self.release(reason="entry failed")
                raise
            state["phase"] = "active"
            state["active_at"] = time.time()
            self._save(state)
            return state["hardware"]

    def resume_entry(self, state: dict) -> dict:
        """Recover an interrupted lease grant only for the original owner."""
        with self._lock:
            if state.get("method") != "lease":
                raise TakeoverError("Cannot resume a non-lease handover")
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
        """Only finish after the host confirms radio return and credential cleanup."""
        with self._lock:
            if self._sealed:
                return False
            state = self.load()
            if not state:
                return True
            if state.get("method") != "lease" or not state.get("token"):
                self._note("Unknown or legacy handover. Check the radio and temporary token manually.")
                return False
            if state.get("phase") == "revoking":
                return self._finish_cleanup(state)
            key = state["token"]
            if state.get("phase") != "restoring":
                state["phase"] = "restoring"
                state["restore_reason"] = reason
                self._save(state)
            try:
                confirmed = False
                if not state.get("lease_id"):
                    status = _data(self.client.ok("GET", "/api/radio_lease", api_key=key))
                    if status.get("holder") == "gdfu.updater" and status.get("lease_id"):
                        state["lease_id"] = status["lease_id"]
                        self._save(state)
                if state.get("lease_id"):
                    result = _data(self.client.ok(
                        "POST", "/api/radio_lease/release",
                        body={"lease_id": state["lease_id"], "radio_closed": True}, api_key=key, timeout=75 if wait else 3
                    ))
                    confirmed = result.get("state") == "idle" and result.get("radio_status") == "ok"
                elif status.get("state") == "idle":
                    stats = _data(self.client.ok("GET", "/api/stats", api_key=key))
                    confirmed = stats.get("radio_status") == "ok"
                if not confirmed:
                    return False
            except (TakeoverError, OSError) as exc:
                self._note(f"Returning the radio is not finished yet: {exc}")
                return False
            # Persist the boundary before DELETE: a retry must never release the
            # lease again or interfere with a subsequent borrower.
            state["phase"] = "revoking"
            self._save(state)
            return self._finish_cleanup(state)

    def _revoke(self, state: dict) -> bool:
        token_id = state.get("token_id")
        if type(token_id) is not int or token_id <= 0:
            return False
        try:
            status, payload = self.client.request(
                "DELETE", f"/api/auth/tokens/{token_id}", api_key=state["token"], timeout=2
            )
        except OSError:
            return False
        # If the DELETE reply was lost the credential may be gone. Require a
        # separate, authenticated dashboard listing before forgetting it.
        self.check_absent_id = token_id if status == 401 else None
        # A failed storage operation can also produce a 404 on Repeater.
        return 200 <= status < 300 and payload.get("success") is True

    def confirm_absent(self, token_id: int, listing: dict) -> None:
        tokens = listing.get("tokens")
        if listing.get("success") is not True or not isinstance(tokens, list):
            return
        if any(not isinstance(t, dict) or type(t.get("id")) is not int or t["id"] == token_id for t in tokens):
            return
        with self._lock:
            state = self.load()
            if (state and state.get("phase") == "revoking"
                    and state.get("token_id") == self.check_absent_id == token_id):
                self._record_revoked(state)

    def _finish_cleanup(self, state: dict) -> bool:
        if not self._revoke(state):
            self._note("Temporary API token cleanup pending. Retrying.")
            return False
        self._record_revoked(state)
        return True

    def _record_revoked(self, state: dict) -> None:
        with self._journal:
            self.check_absent_id = None
            if state.get("needs_fence"):
                self._write({"method": "lease", "phase": "fencing"})
                self._note("Waiting for Repeater to confirm radio recovery")
            elif not self._sealed:
                self._clear()
                self._note("The repeater has its radio back")

    def retire_on_stop(self) -> None:
        """Last chance to revoke our key before process exit, not a release.

        On a blocked open/acquire or host-initiated expiry the managed host
        must wait for this process to exit before it can restore the radio.
        Never send radio_closed here. Check recovery on next discovery.
        """
        with self._journal:
            self._sealed = True
            state = self.load()
            if not state or state.get("method") != "lease" or not state.get("token"):
                return
            if state.get("phase") == "revoking":
                return  # The failed DELETE is already saved for retry on startup.
            state.update(phase="revoking", needs_fence=True)
            self._write(state)
        self._finish_cleanup(state)
