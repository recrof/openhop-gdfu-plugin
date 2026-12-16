"""A fake openHop Repeater API: just the endpoints the takeover uses."""

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

JWT = "jwt-ok"


class FakeRepeater:
    def __init__(self, radio_type="sx1262", restart_delay=0.3, lease=False):
        self.support_lease = lease
        self.lease = None
        self.fail_restore = False
        self.fail_renew = False
        self.lease_requests = []
        self.config = {
            "radio_type": radio_type,
            "sx1262": {"bus_id": 0, "cs_id": 0, "reset_pin": 18, "busy_pin": 20, "irq_pin": 16},
            "radio": {"frequency": 869618000, "tx_power": 22},
        }
        self.running_radio_type = radio_type
        self.restart_delay = restart_delay
        self.restarting_until = 0.0
        self.tokens = {}
        self.calls = []
        self.next_id = 7
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _auth(self):
                if self.headers.get("Authorization") == f"Bearer {JWT}":
                    return True
                return self.headers.get("X-API-Key") in fake.tokens.values()

            def _send(self, code, body):
                raw = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _body(self):
                n = int(self.headers.get("Content-Length") or 0)
                return json.loads(self.rfile.read(n) or b"{}")

            def handle_one(self, method):
                fake.calls.append((method, self.path))
                if time.monotonic() < fake.restarting_until:
                    return self._send(503, {"success": False, "error": "restarting"})
                if not self._auth():
                    return self._send(401, {"success": False, "error": "unauthorized"})
                if fake.support_lease and self.path.startswith("/api/radio_lease"):
                    if method == "GET":
                        return self._send(200, {"success": True, "data": {
                            "supported": True, "protocol_version": 2, "state": "leased" if fake.lease else "idle",
                            "hardware": fake.config, "holder": "gdfu.updater" if fake.lease else None, "lease_id": (fake.lease or {}).get("lease_id"),
                        }})
                    body = self._body()
                    fake.lease_requests.append((self.path, body))
                    if self.path.endswith('/acquire'):
                        if body.get('protocol_version') != 2:
                            return self._send(409, {"success": False, "error": "upgrade plugin"})
                        fake.lease = {"lease_id": "lease-1", "hardware": fake.config, "ttl_s":120}
                        return self._send(200, {"success": True, "data": fake.lease})
                    if self.path.endswith('/renew'):
                        if fake.fail_renew:
                            return self._send(404, {"success": False, "error": "lease lost"})
                        return self._send(200, {"success": True, "data": fake.lease})
                    if self.path.endswith('/release'):
                        if body.get('radio_closed') is not True or fake.fail_restore:
                            return self._send(503, {"success": False, "error": "restore unconfirmed"})
                        fake.lease = None
                        return self._send(200, {"success": True, "data": {"released": True, "state":"idle", "radio_status":"ok"}})
                if method == "GET" and self.path == "/api/config_export":
                    return self._send(200, {"success": True, "data": {"config": fake.config}})
                if self.path == "/api/auth/tokens":
                    if method == "POST":
                        tid = fake.next_id
                        fake.next_id += 1
                        fake.tokens[tid] = f"tok{tid}"
                        return self._send(200, {"success": True, "token": f"tok{tid}", "token_id": tid})
                    return self._send(200, {"success": True, "tokens": []})
                if method == "DELETE" and self.path.startswith("/api/auth/tokens/"):
                    fake.tokens.pop(int(self.path.rsplit("/", 1)[1]), None)
                    return self._send(200, {"success": True})
                if method == "POST" and self.path == "/api/config_import":
                    fake.config.update(self._body()["config"])
                    return self._send(200, {"success": True, "restart_required": True})
                if method == "POST" and self.path == "/api/restart_service":
                    def later():
                        time.sleep(0.05)
                        fake.restarting_until = time.monotonic() + fake.restart_delay
                        fake.running_radio_type = fake.config["radio_type"]
                    threading.Thread(target=later, daemon=True).start()
                    return self._send(200, {"success": True})
                if method == "GET" and self.path == "/api/stats":
                    rt = str(fake.running_radio_type).lower()
                    return self._send(200, {"radio_status": "leased" if fake.lease else "disabled" if rt in ("none", "null") else "ok"})
                if method == "GET" and self.path == "/api/radio_lease":
                    return self._send(404, {"success": False})
                return self._send(404, {"success": False, "error": "nope"})

            def do_GET(self):
                self.handle_one("GET")

            def do_POST(self):
                self.handle_one("POST")

            def do_DELETE(self):
                self.handle_one("DELETE")

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
