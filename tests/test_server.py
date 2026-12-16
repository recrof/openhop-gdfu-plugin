import json
import tempfile
import time
import unittest
import urllib.error
import urllib.request

from fake_repeater import JWT, FakeRepeater
from helpers import make_package
from openhop_gdfu import takeover as tk
from openhop_gdfu.engine import GdfuEngine
from openhop_gdfu.library import FirmwareLibrary
from openhop_gdfu.server import Api, serve
from openhop_gdfu.sim import SimRadio, SimulatedTarget


class ServerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.fake = FakeRepeater()
        client = tk.RepeaterClient(self.fake.url)
        settings = {"simulate": True, "default_profile": 2}
        self.target = SimulatedTarget(target_id=0xCAFE0001, profile=2, erase_s=0.0)
        radio = SimRadio([self.target], beacon_interval_s=0.2)
        self.engine = GdfuEngine(settings, tk.Takeover(self.tmp.name, client), lambda hw: radio)
        api = Api(self.engine, FirmwareLibrary(self.tmp.name), client, settings, "test")
        self.httpd = serve(api, "127.0.0.1", 0)
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def tearDown(self):
        self.httpd.shutdown()
        self.fake.close()
        self.tmp.cleanup()

    def call(self, method, path, body=None, token=JWT, headers=None):
        h = {"Authorization": f"Bearer {token}", **(headers or {})}
        data = None
        if isinstance(body, (bytes, bytearray)):
            data = bytes(body)
        elif body is not None:
            data = json.dumps(body).encode()
            h["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=h)
        try:
            with urllib.request.urlopen(req) as resp:
                return resp.status, json.loads(resp.read()), resp.headers
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}"), e.headers

    def test_requires_dashboard_login(self):
        self.assertEqual(self.call("GET", "/api/status", token="nope")[0], 401)
        self.assertEqual(self.call("GET", "/api/status")[0], 200)

    def test_cors_only_for_same_host(self):
        _, _, h = self.call("GET", "/api/status", headers={"Origin": "http://127.0.0.1:8000"})
        self.assertEqual(h.get("Access-Control-Allow-Origin"), "http://127.0.0.1:8000")
        _, _, h = self.call("GET", "/api/status", headers={"Origin": "http://evil.example"})
        self.assertIsNone(h.get("Access-Control-Allow-Origin"))

    def test_upload_enter_flash_exit(self):
        raw, image = make_package(1024)
        code, body, _ = self.call("POST", "/api/firmware", raw, headers={"X-Filename": "meshcore%20rak.zip"})
        self.assertEqual(code, 200, body)
        fid = body["data"]["id"]
        self.assertEqual(self.call("POST", "/api/firmware", b"junk")[0], 400)
        self.assertEqual(self.call("POST", "/api/flash", {"target_id": "CAFE0001", "firmware_id": fid})[0], 409)
        self.assertEqual(self.call("POST", "/api/mode/enter", {"profile": 2, "tx_power": 12})[0], 200)
        end = time.monotonic() + 10
        while time.monotonic() < end:
            st = self.call("GET", "/api/status")[1]["data"]
            if st["mode"] == "ready" and st["targets"]:
                break
            time.sleep(0.05)
        self.assertEqual(st["targets"][0]["id"], "CAFE0001")
        self.assertEqual(st["tx_power"], 12)
        self.assertEqual(self.call("POST", "/api/flash", {"target_id": "CAFE0001", "firmware_id": fid})[0], 200)
        while time.monotonic() < end:
            st = self.call("GET", "/api/status")[1]["data"]
            if st["job"] and st["job"]["state"] in ("done", "failed"):
                break
            time.sleep(0.05)
        self.assertEqual(st["job"]["state"], "done", st["job"])
        self.assertEqual(self.target.flashed, image)
        self.assertEqual(self.call("POST", "/api/mode/exit", {})[0], 200)


if __name__ == "__main__":
    unittest.main()
