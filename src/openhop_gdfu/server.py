"""The plugin's own small HTTP API.

openHop serves a plugin's static UI at /plugins/{id}/ but routes no API calls
to plugins, so the service listens on its own port (api_port, 8020 by default).
The page finds the port in the plugin's runtime snapshot.

Every request carries the dashboard's own login (the Bearer JWT the dashboard
keeps in localStorage); it is checked against the repeater, so this API
accepts exactly the people the dashboard does. CORS is answered only for pages
served from the same host name as this API.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import protocol as p
from .firmware import MAX_PACKAGE_BYTES, FirmwareError
from .radio import MODEM_DEFAULT, MODEM_TYPES, hardware_summary
from .takeover import TakeoverError

log = logging.getLogger("gdfu.api")

AUTH_CACHE_S = 60


class Api:
    def __init__(self, engine, library, client, settings: dict, version: str):
        self.engine = engine
        self.library = library
        self.client = client
        self.settings = settings
        self.version = version
        self._auth_cache: dict[str, float] = {}
        self._auth_lock = threading.Lock()

    def authorised(self, bearer: str) -> bool:
        if not bearer:
            return False
        key = hashlib.sha256(bearer.encode()).hexdigest()
        now = time.monotonic()
        with self._auth_lock:
            if self._auth_cache.get(key, 0) > now:
                return True
        # Snapshot before the request: a listing fetched before a new token was
        # created must not be allowed to clear its recovery record.
        pending = self.engine.takeover.check_absent_id
        try:
            status, listing = self.client.request("GET", "/api/auth/tokens", bearer=bearer, timeout=5)
        except OSError:
            return False
        if status == 200:
            if pending is not None:
                self.engine.takeover.confirm_absent(pending, listing)
            with self._auth_lock:
                self._auth_cache = {k: v for k, v in self._auth_cache.items() if v > now}
                self._auth_cache[key] = now + AUTH_CACHE_S
            return True
        return False

    def hardware(self, bearer: str) -> dict:
        if self.settings.get("simulate"):
            return {
                "summary": {"radio_type": "simulated", "supported": True, "reason": None, "mesh_frequency_hz": None},
                "method": "simulation",
            }
        # Show the leased hardware even if discovery is temporarily unavailable.
        state = self.engine.takeover.load()
        if state and state.get("method") == "lease" and isinstance(state.get("hardware"), dict):
            info = {"summary": hardware_summary(state["hardware"], state.get("gfsk_preset", MODEM_DEFAULT)), "method": state.get("method")}
        else:
            info = self.engine.takeover.inspect(bearer)
            info = {k: info[k] for k in ("summary", "method", "requires_radio_id", "radios") if k in info}
        return info


def make_handler(api: Api, dev_no_auth: bool = False):
    class Handler(BaseHTTPRequestHandler):
        server_version = "openhop-gdfu"
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):  # quiet: the plugin log is bounded
            log.debug("%s " + fmt, self.address_string(), *args)

        # -- plumbing -----------------------------------------------------

        def _origin_allowed(self) -> str | None:
            origin = self.headers.get("Origin")
            if not origin:
                return None
            allowed = api.settings.get("allowed_origins") or []
            if origin in allowed:
                return origin
            host = (self.headers.get("Host") or "").rsplit(":", 1)[0].strip("[]").lower()
            o_host = (urllib.parse.urlsplit(origin).hostname or "").lower()
            return origin if host and o_host == host else None

        def _send(self, status: int, body=None, content_type="application/json"):
            raw = b"" if body is None else (json.dumps(body).encode() if content_type == "application/json" else body)
            self.send_response(status)
            origin = self._origin_allowed()
            if origin:
                self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Vary", "Origin")
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if raw:
                self.wfile.write(raw)

        def _ok(self, data=None):
            self._send(200, {"success": True, "data": data})

        def _err(self, status: int, message: str):
            self._send(status, {"success": False, "error": message})

        def _bearer(self) -> str:
            auth = self.headers.get("Authorization", "")
            return auth[7:].strip() if auth.startswith("Bearer ") else ""

        def _json(self) -> dict:
            n = int(self.headers.get("Content-Length") or 0)
            if n > 64 * 1024:
                raise ValueError("request body too large")
            if not n:
                return {}
            data = json.loads(self.rfile.read(n).decode() or "{}")
            if not isinstance(data, dict):
                raise ValueError("expected a JSON object")
            return data

        def do_OPTIONS(self):
            self.send_response(204)
            origin = self._origin_allowed()
            if origin:
                self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
                self.send_header(
                    "Access-Control-Allow-Headers", "Authorization, Content-Type, X-Filename, X-GDFU-Visible"
                )
                self.send_header("Access-Control-Max-Age", "600")
                self.send_header("Vary", "Origin")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self):
            self._route("GET")

        def do_POST(self):
            self._route("POST")

        def do_DELETE(self):
            self._route("DELETE")

        # -- routes -------------------------------------------------------

        def _route(self, method: str):
            path = urllib.parse.urlsplit(self.path).path.rstrip("/") or "/"
            if method == "GET" and path == "/api/ping":
                return self._ok({"version": api.version})
            bearer = self._bearer()
            if not dev_no_auth and not api.authorised(bearer):
                # Drain an unread upload so the connection stays sane.
                return self._err(401, "sign in to the openHop dashboard first")
            if self.headers.get("X-GDFU-Visible") == "1":
                api.engine.touch()
            e = api.engine
            try:
                if method == "GET" and path == "/api/status":
                    return self._ok({**e.status(), "version": api.version})
                if method == "GET" and path == "/api/hardware":
                    return self._ok(api.hardware(bearer))
                if method == "POST" and path == "/api/mode/enter":
                    body = self._json()
                    info = api.hardware(bearer)
                    radio_id = body.get("radio_id")
                    pause_all = body.get("pause_all", False)
                    profile, power = body.get("profile"), body.get("tx_power")
                    choice = e.takeover.select(info, radio_id, pause_all, profile, power)
                    e.enter(bearer, profile, power, radio_id, pause_all, expected=choice)
                    return self._ok({"mode": e.mode})
                if method == "POST" and path == "/api/mode/exit":
                    e.exit("requested from the GDFU page", force=bool(self._json().get("force")))
                    return self._ok({"mode": e.mode})
                if method == "POST" and path == "/api/settings":
                    body = self._json()
                    if "radio_id" in body or "pause_all" in body:
                        raise TakeoverError("Exit GDFU before changing radio or pause scope")
                    if e.mode == "off":
                        hw = api.hardware(bearer)
                        if hw.get("requires_radio_id") or hw["summary"]["radio_type"] in MODEM_TYPES:
                            return self._err(409, "Choose settings when entering GDFU mode")
                    e.update_settings(body.get("profile"), body.get("tx_power"))
                    return self._ok({"profile": e.profile, "tx_power": e.tx_power})
                if method == "POST" and path == "/api/targets/clear":
                    e.clear_targets()
                    return self._ok()
                if method == "GET" and path == "/api/firmware":
                    return self._ok(api.library.list())
                if method == "POST" and path == "/api/firmware":
                    n = int(self.headers.get("Content-Length") or 0)
                    if n <= 0:
                        return self._err(400, "empty upload")
                    if n > MAX_PACKAGE_BYTES:
                        return self._err(413, f"package larger than {MAX_PACKAGE_BYTES} bytes")
                    raw = self.rfile.read(n)
                    name = urllib.parse.unquote(self.headers.get("X-Filename") or "firmware.zip")
                    return self._ok(api.library.add(name, raw))
                m = re.fullmatch(r"/api/firmware/([0-9a-f]{16})", path)
                if method == "DELETE" and m:
                    return self._ok({"deleted": api.library.delete(m.group(1))})
                if method == "POST" and path == "/api/flash":
                    body = self._json()
                    target_id = p.parse_target_id(body.get("target_id"))
                    pkg = api.library.get(body.get("firmware_id"))
                    e.flash(target_id, pkg, body.get("firmware_id"))
                    return self._ok(e.job)
                if method == "POST" and path == "/api/flash/cancel":
                    e.cancel()
                    return self._ok()
                return self._err(404, "no such endpoint")
            except (FirmwareError, ValueError) as exc:
                return self._err(400, str(exc))
            except TakeoverError as exc:
                return self._err(409, str(exc))
            except Exception as exc:  # noqa: BLE001
                log.exception("API error")
                return self._err(500, str(exc))

    return Handler


def serve(api: Api, bind: str, port: int, dev_no_auth: bool = False) -> ThreadingHTTPServer:
    httpd = ThreadingHTTPServer((bind, port), make_handler(api, dev_no_auth))
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, name="gdfu-http", daemon=True).start()
    log.info("GDFU API listening on %s:%d", bind, port)
    return httpd
