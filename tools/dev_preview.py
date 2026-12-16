"""Preview the plugin page without a repeater.

Serves a built openHop dashboard (for its stylesheet) as if it were the
repeater, the plugin UI under /plugins/gdfu.updater/, and a runtime snapshot
pointing the page at a plugin service started in simulation mode:

    OPENHOP_PLUGIN_DATA=/tmp/gdfu-dev OPENHOP_GDFU_DEV_NO_AUTH=1 \
      PYTHONPATH=src python3 -m openhop_gdfu      # with /tmp/gdfu-dev/config.json:
                                                  # {"simulate": true, "api_bind": "127.0.0.1"}
    python3 tools/dev_preview.py <openhop_repeater>/repeater/web/html

then open http://127.0.0.1:8765/plugins/gdfu.updater/ and, once, run
localStorage.setItem('pymc_jwt_token', 'dev') in the page's console.
"""

import json
import mimetypes
import os
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DASH = os.path.abspath(sys.argv[1])
UI = os.path.join(os.path.dirname(__file__), "..", "ui")
PORT = int(os.environ.get("PREVIEW_PORT", "8765"))


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _file(self, root, rel):
        path = os.path.realpath(os.path.join(root, rel))
        if not path.startswith(os.path.realpath(root)) or not os.path.isfile(path):
            self.send_error(404)
            return
        with open(path, "rb") as fh:
            data = fh.read()
        self.send_response(200)
        self.send_header("Content-Type", mimetypes.guess_type(path)[0] or "application/octet-stream")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path = self.path.split("?")[0]
        if path.startswith("/api/plugins/runtime"):
            body = json.dumps({"id": "gdfu.updater", "exists": True, "runtime": {"api_port": 8020}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif path.startswith("/plugins/gdfu.updater/"):
            rel = path[len("/plugins/gdfu.updater/"):] or "index.html"
            self._file(UI, rel)
        elif path == "/":
            self._file(DASH, "index.html")
        else:
            self._file(DASH, path.lstrip("/"))


print(f"preview on http://127.0.0.1:{PORT}/plugins/gdfu.updater/")
ThreadingHTTPServer(("127.0.0.1", PORT), H).serve_forever()
