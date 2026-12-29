"""Borrow one radio using openHop Repeater radio lease protocol 2.

Persist ownership before acquisition so recovery does not depend on a live
browser session. Never change the repeater configuration or restart its service.
"""

from __future__ import annotations

import http.client
import json
import logging
import math
import os
import threading
import time
import urllib.error
import urllib.request
from typing import Callable, Optional

from .radio import MODEM_DEFAULT, MODEM_TYPES, SUPPORTED_RADIO_TYPES, hardware_summary, modem_options

log = logging.getLogger("gdfu.takeover")

TOKEN_NAME = "GDFU Updater (temporary, revoked when the radio is returned)"
# An entry older than this, found at start-up, is abandoned rather than resumed.
ENTRY_RESUME_WINDOW_S = 300


class TakeoverError(RuntimeError):
    pass


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        # Never forward a bearer, API key or packet to a redirect target.
        return None


class RepeaterClient:
    def __init__(self, base_url: str, timeout: float = 10.0):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self._opener = urllib.request.build_opener(_NoRedirect)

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
            with self._opener.open(req, timeout=timeout or self.timeout) as resp:
                raw = resp.read()
                status = resp.status
        except urllib.error.HTTPError as exc:
            raw = exc.read() or b""
            status = exc.code
        except http.client.HTTPException:
            raise OSError("Incomplete response from Repeater") from None
        try:
            payload = json.loads(raw.decode() or "{}")
        except (ValueError, UnicodeDecodeError):
            payload = {"raw": raw[:200].decode(errors="replace")}
        if not isinstance(payload, dict):
            payload = {"data": payload}
        return status, payload

    def ok(self, method, path, **kw) -> dict:
        status, payload = self.request(method, path, **kw)
        if not 200 <= status < 300 or payload.get("success") is False:
            raise TakeoverError(f"{method} {path}: HTTP {status}")
        return payload

    def lease(self, action: str, key: str, body=None, timeout=10) -> dict:
        """One owner-bound call. Never replay or log a body, lease ID or raw error."""
        path = "/api/radio_lease" + ("/" + action if action else "")
        try:
            status, payload = self.request(
                "POST" if action else "GET", path, body=body, api_key=key, timeout=timeout
            )
        except (OSError, http.client.HTTPException):
            raise TakeoverError(f"Repeater {action or 'lease status'} response lost") from None
        if status != 200 or payload.get("success") is not True or not isinstance(payload.get("data"), dict):
            code = payload.get("error_code")
            if code not in ("lease_busy", "lease_expired", "lease_not_found", "lease_owner_mismatch",
                            "gfsk_tx_denied", "gfsk_tag_reused", "modem_offline", "unsupported_radio",
                            "radio_id_required", "invalid_radio_id", "invalid_pause_all", "unknown_radio",
                            "invalid_holder", "radio_busy", "suspend_failed", "restore_failed", "operation_pending"):
                code = "unconfirmed response"
            raise TakeoverError(f"Repeater {action or 'lease status'}: HTTP {status} ({code})")
        return payload["data"]


def _data(payload: dict) -> dict:
    inner = payload.get("data")
    return inner if isinstance(inner, dict) else payload


def _modem_limit(data: dict) -> Optional[str]:
    if data.get("gfsk_tx_allowed") is not True:
        return "Repeater does not allow modem GFSK TX"
    for name in ("gfsk_rx_capable", "gfsk_tx_capable"):
        # Unknown until negotiated. A cached negative is definitive.
        if data.get(name) is not None and data[name] is not True:
            return "Modem does not support duplex GFSK"
    return None


def _fabric_info(data: dict) -> dict:
    """Project the loaded inventory; a row is not a hardware grant."""
    rows = data.get("radios")
    if data.get("radio_type") != "fabric" or not isinstance(rows, list):
        raise TakeoverError("Invalid Repeater radio inventory")
    radios = []
    seen = set()
    for entry in rows:
        if not isinstance(entry, dict):
            raise TakeoverError("Invalid Repeater radio entry")
        rid, kind = entry.get("radio_id"), entry.get("radio_type")
        if (not isinstance(rid, str) or not rid.strip() or rid in seen
                or not isinstance(kind, str)):
            raise TakeoverError("Missing or duplicate radio ID or invalid radio type")
        seen.add(rid)
        freq = entry.get("frequency_hz")
        row = {"radio_id": rid, "radio_type": kind, "is_default": entry.get("is_default") is True,
               "frequency_hz": freq if type(freq) is int else None, "supported": True}
        reason = None
        if kind in MODEM_TYPES:
            for name in ("gfsk_rx_capable", "gfsk_tx_capable", "gfsk_tx_allowed"):
                row[name] = entry.get(name) if type(entry.get(name)) is bool else None
            modem_options(entry.get("hardware") if isinstance(entry.get("hardware"), dict) else entry, row)
            reason = _modem_limit(entry)
        elif kind not in SUPPORTED_RADIO_TYPES:
            reason = "unsupported_radio"
        if entry.get("supported") is not True:
            value = entry.get("reason")
            reason = value if isinstance(value, str) and value else "radio_unavailable"
        if reason:
            row.update(supported=False, reason=reason)
        radios.append(row)
    supported = data.get("supported") is True and any(r["supported"] for r in radios)
    summary = {"radio_type": "fabric", "supported": supported, "mesh_frequency_hz": None,
               "reason": None if supported else data.get("reason") or "No GDFU radio available"}
    return {"method": "lease", "summary": summary, "requires_radio_id": True, "radios": radios}


def _modem_hardware(hw: dict, summary: dict) -> dict:
    # Never persist addresses, serial paths or credentials, even if a host includes them.
    result = {"radio_type": hw["radio_type"]}
    rx = hw.get("gfsk_rx")
    if isinstance(rx, dict):
        result["gfsk_rx"] = {k: rx.get(k) for k in ("preset", "frequency_hz")}
    if summary["mesh_frequency_hz"] is not None:
        result["radio"] = {"frequency": summary["mesh_frequency_hz"]}
    return result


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

    def inspect(self, bearer: Optional[str], *, api_key=None) -> dict:
        """Require protocol 2 before creating a token or touching the radio."""
        status, payload = self.client.request("GET", "/api/radio_lease", bearer=bearer, api_key=api_key)
        data = _data(payload)
        if (status != 200 or payload.get("success") is not True or not isinstance(payload.get("data"), dict)
                or data.get("protocol_version") != 2):
            raise TakeoverError(f"GDFU requires Repeater radio lease protocol 2 (HTTP {status})")
        if data.get("state") != "idle":
            raise TakeoverError("Repeater radio lease is not idle; wait for radio recovery")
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
        if data.get("requires_radio_id") is True:
            return _fabric_info(data)
        if data.get("requires_radio_id", False) is not False or data.get("radio_type") == "fabric":
            raise TakeoverError("Invalid radio selection contract")
        if data.get("supported") is not True:
            raise TakeoverError(data.get("reason") or "This radio cannot be leased")
        hw = data.get("hardware")
        if not isinstance(hw, dict):
            raise TakeoverError("The repeater did not return hardware capabilities")
        summary = hardware_summary(hw)
        kind = summary["radio_type"]
        if kind in MODEM_TYPES or data.get("radio_type") in MODEM_TYPES:
            if data.get("radio_type") != kind or hw.get("radio_type") != kind:
                raise TakeoverError("Inconsistent modem type in Repeater discovery")
            modem_options(hw, summary)
            reason = _modem_limit(data)
            if reason:
                summary.update(supported=False, reason=reason)
            hw = _modem_hardware(hw, summary)
        elif data.get("radio_type", kind) != kind:
            raise TakeoverError("Inconsistent native radio type in Repeater discovery")
        return {"hardware": hw, "summary": summary, "method": "lease"}

    # -- entry ------------------------------------------------------------

    @staticmethod
    def select(info, radio_id=None, pause_all=False, profile=None, tx_power=None) -> dict:
        """Validate a literal choice. A default route is never an implicit selection."""
        if type(pause_all) is not bool:
            raise TakeoverError("Pause entire mesh must be a boolean")
        summary = info["summary"]
        if not summary["supported"]:
            raise TakeoverError(summary["reason"])
        if info.get("requires_radio_id"):
            if not isinstance(radio_id, str) or not radio_id.strip():
                raise TakeoverError("Select a radio before entering GDFU mode")
            rows = info["radios"]
            row = next((r for r in rows if r["radio_id"] == radio_id), None)
            if row is None:
                raise TakeoverError("The selected radio is no longer available")
            if not row["supported"]:
                raise TakeoverError(row["reason"])
            choice = {"radio_id": radio_id, "radio_type": row["radio_type"],
                      "frequency_hz": row["frequency_hz"], "is_default": row["is_default"],
                      "single_member": len(rows) == 1, "pause_all": pause_all or len(rows) == 1}
        else:
            if radio_id is not None or pause_all:
                raise TakeoverError("This Repeater has no selectable radio fabric")
            choice = {"radio_type": summary["radio_type"]}
        if choice["radio_type"] in MODEM_TYPES:
            options = (row if info.get("requires_radio_id") else summary).get("gfsk_presets")
            allowed = [item["preset"] for item in options] if options is not None else [MODEM_DEFAULT]
            preset = MODEM_DEFAULT if profile is None else profile
            if type(preset) is not int or preset not in allowed or tx_power is not None:
                raise TakeoverError("Choose an available modem profile; TX power is firmware-controlled")
            if options is not None:
                choice["gfsk_preset"] = preset
        return choice

    def acquire(self, bearer: str, profile=None, tx_power=None, radio_id=None,
                pause_all=False, expected=None) -> dict:
        """Return the selected hardware only after verifying the actual grant."""
        with self._lock:
            if self._sealed or self.phase not in ("off", "fencing"):
                raise TakeoverError("a previous GDFU session has not finished cleanup")
            info = self.inspect(bearer)
            choice = self.select(info, radio_id, pause_all, profile, tx_power)
            if expected is not None and choice != expected:
                raise TakeoverError("The radio selection changed. Refresh and try again.")
            hw = info.get("hardware") or {"radio_type": choice["radio_type"]}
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
                **choice,
                "started_at": time.time(),
            }
            try:
                self._save(state)
            except (OSError, TakeoverError):
                # No lease requested yet. Do not strand a credential on a full disk.
                if not self._revoke(state):
                    self._note("Cannot save or revoke the temporary token; revoke it in Repeater")
                raise
            # Dashboard discovery uses the user's JWT. Recheck the live selection
            # under the same temporary principal that will actually borrow it.
            try:
                current = self.inspect(None, api_key=token)
                if self.select(current, radio_id, pause_all, profile, tx_power) != choice:
                    raise TakeoverError("The radio selection changed before acquisition")
            except Exception:
                # No borrow was attempted. Do not try to return somebody else's lease.
                state["phase"] = "revoking"
                self._save(state)
                self._finish_cleanup(state)
                raise
            try:
                self._lease_acquire(state, pause_all)
            except Exception as exc:
                self._note(f"Could not take the radio ({exc}); checking radio return")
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
            if state.get("hardware", {}).get("radio_type") in MODEM_TYPES:
                raise TakeoverError("Interrupted modem sessions must be released, not resumed")
            lease = self.client.lease("", state["token"])
            if (lease.get("state") != "leased" or not lease.get("lease_id")
                    or state.get("lease_id", lease["lease_id"]) != lease["lease_id"]):
                raise TakeoverError("The original radio lease is no longer available")
            state["lease_id"] = lease["lease_id"]
            state["hardware"] = self._check_grant(lease, state)
            # Status alone may describe an expired TTL. Verify selection again.
            self._renew(state)
            state["phase"] = "active"
            state["active_at"] = time.time()
            self._save(state)
            return state["hardware"]

    def _lease_acquire(self, state: dict, pause_all: bool) -> None:
        self._note("Requesting the selected radio from Repeater")
        request = {"holder": "gdfu.updater", "ttl_s": 120, "confirm_mesh_suspend": True, "protocol_version": 2}
        if "radio_id" in state:
            request.update(radio_id=state["radio_id"], pause_all=pause_all)
        if state["hardware"]["radio_type"] in MODEM_TYPES:
            request["gfsk_tx"] = True
            if "gfsk_preset" in state:
                request["gfsk_preset"] = state["gfsk_preset"]
        lease = self.client.lease("acquire", state["token"], request, timeout=75)
        if not isinstance(lease.get("lease_id"), str) or not lease["lease_id"]:
            raise TakeoverError("The repeater did not confirm a radio lease")
        state["lease_id"] = lease["lease_id"]
        self._save(state)  # Even a mismatched grant must be returned without opening hardware.
        state["hardware"] = self._check_grant(lease, state)
        state["gfsk_tx"] = request.get("gfsk_tx", False)

    @staticmethod
    def _check_grant(lease: dict, state: dict) -> dict:
        hw = lease.get("hardware")
        kind = state["hardware"]["radio_type"]
        if (lease.get("protocol_version") != 2 or lease.get("holder") != "gdfu.updater"
                or lease.get("lease_id") != state["lease_id"] or lease.get("radio_type") != kind
                or not isinstance(hw, dict) or hw.get("radio_type") != kind
                or lease.get("radio_id") != state.get("radio_id")):
            raise TakeoverError("Repeater did not confirm the requested radio and lease")
        if "radio_id" in state and lease.get("pause_all") is not state["pause_all"]:
            raise TakeoverError("Repeater did not confirm the requested mesh pause")
        try:
            summary = hardware_summary(hw, state.get("gfsk_preset", MODEM_DEFAULT))
        except (ValueError, TypeError, OverflowError):
            raise TakeoverError("Invalid radio hardware metadata") from None
        if (state.get("frequency_hz") is not None and summary["mesh_frequency_hz"] is not None
                and state["frequency_hz"] != summary["mesh_frequency_hz"]):
            raise TakeoverError("The selected radio frequency changed")
        if not summary["supported"]:
            raise TakeoverError("The granted hardware does not support GDFU")
        if kind in MODEM_TYPES:
            if lease.get("gfsk_tx") is not True:
                raise TakeoverError("Repeater did not confirm a duplex modem lease")
            return _modem_hardware(hw, summary)
        if lease.get("gfsk_tx", False) is not False:
            raise TakeoverError("Unexpected modem grant for a native radio")
        if kind == "sx1262_ch341" and "radio_id" in state and not state["single_member"]:
            ch = hw.get("ch341") if isinstance(hw.get("ch341"), dict) else {}
            serial = str(ch.get("serial_number") or ch.get("serial") or "").strip()
            address = ch.get("address", ch.get("device_address"))
            if not serial and (ch.get("bus") in (None, "") or address in (None, "")):
                raise TakeoverError("The selected CH341 needs a dedicated adapter selector")
        return hw

    def check_modem_retry(self, state: dict) -> None:
        """Recheck the original owner's live grant, without extending it."""
        view = self.client.lease("", state["token"], timeout=2)
        expiry = view.get("expires_at")
        if (view.get("state") != "leased" or view.get("gfsk_tx_allowed") is not True
                or type(expiry) not in (int, float) or not math.isfinite(expiry) or expiry <= time.time()
                or self._check_grant(view, state) != state["hardware"]):
            raise TakeoverError("Modem lease expired or changed before busy retry")

    def _renew(self, state: dict) -> None:
        reply = self.client.lease("renew", state["token"], {"lease_id": state["lease_id"], "ttl_s": 120})
        if self._check_grant(reply, state) != state["hardware"]:
            raise TakeoverError("Radio hardware changed during renewal")

    def renew(self) -> None:
        with self._lock:
            state = self.load()
            if state and state.get("method") == "lease" and state.get("phase") == "active":
                self._renew(state)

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
                if not state.get("lease_id"):
                    status = self.client.lease("", key)
                    if status.get("holder") == "gdfu.updater" and status.get("lease_id"):
                        state["lease_id"] = status["lease_id"]
                        self._save(state)
                    elif not self._returned(status, key):
                        return False
                if state.get("lease_id"):
                    try:
                        result = self.client.lease(
                            "release", key, {"lease_id": state["lease_id"], "radio_closed": True},
                            timeout=75 if wait else 3,
                        )
                    except TakeoverError:
                        # A lost HTTP reply is not permission to replay a packet or
                        # forget the key. Reconcile with this same owner first.
                        if not self._returned(self.client.lease("", key, timeout=2), key):
                            raise
                    else:
                        if result.get("state") != "idle" or result.get("radio_status") != "ok":
                            return False
            except (TakeoverError, OSError) as exc:
                self._note(f"Returning the radio is not finished yet: {exc}")
                return False
            # Persist the boundary before DELETE: a retry must never release the
            # lease again or interfere with a subsequent borrower.
            state["phase"] = "revoking"
            self._save(state)
            return self._finish_cleanup(state)

    def _returned(self, status: dict, key: str) -> bool:
        if status.get("state") != "idle" or status.get("protocol_version") != 2:
            return False
        stats = _data(self.client.ok("GET", "/api/stats", api_key=key, timeout=2))
        return stats.get("radio_status") == "ok"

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
            if state.get("hardware", {}).get("radio_type") in MODEM_TYPES:
                # Repeater owns the modem link. Keep the journal and owner until a
                # healthy return can be confirmed on the next managed startup.
                return
            state.update(phase="revoking", needs_fence=True)
            self._write(state)
        self._finish_cleanup(state)
