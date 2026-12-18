"""Entry point the openHop plugin manager starts (console script `openhop-gdfu`)."""

from __future__ import annotations

import json
import logging
import os
import signal
import sys
import threading
import time

from . import __version__
from .engine import GdfuEngine
from .library import FirmwareLibrary
from .server import Api, serve
from .takeover import RepeaterClient, Takeover

log = logging.getLogger("gdfu")

DEFAULTS = {
    "api_port": 8020,
    "api_bind": "0.0.0.0",  # nosec B104 - the browser must reach it; every call is authenticated
    "public_api_url": "",
    "repeater_url": "http://127.0.0.1:8000",
    "idle_timeout_minutes": 10,
    "max_session_minutes": 60,
    "default_profile": 2,
    "default_tx_power": 10,
    "simulate": False,
    "allowed_origins": [],
}


def load_settings(data_dir: str) -> dict:
    settings = dict(DEFAULTS)
    path = os.path.join(data_dir, "config.json")
    try:
        with open(path, encoding="utf-8") as fh:
            user = json.load(fh)
        if isinstance(user, dict):
            settings.update({k: v for k, v in user.items() if k in DEFAULTS})
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as exc:
        log.error("config.json unreadable (%s); using defaults", exc)
    return settings


def write_runtime(data_dir: str, snapshot: dict) -> None:
    path = os.path.join(data_dir, "runtime.json")
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(snapshot, fh)
    os.replace(tmp, path)


def main() -> int:
    logging.basicConfig(
        level=logging.INFO, stream=sys.stdout, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    data_dir = os.environ.get("OPENHOP_PLUGIN_DATA") or os.path.abspath("gdfu-data")
    os.makedirs(data_dir, exist_ok=True)
    settings = load_settings(data_dir)
    client = RepeaterClient(settings["repeater_url"])
    takeover = Takeover(data_dir, client)
    library = FirmwareLibrary(data_dir)

    if settings.get("simulate"):
        from .sim import SimRadio

        def radio_factory(hw):
            return SimRadio()

    else:
        from .radio import Sx1262Gfsk

        def radio_factory(hw):
            return Sx1262Gfsk(hw)

    dirty = threading.Event()
    engine = GdfuEngine(settings, takeover, radio_factory, on_change=dirty.set)
    api = Api(engine, library, client, settings, __version__)
    dev_no_auth = os.environ.get("OPENHOP_GDFU_DEV_NO_AUTH") == "1" and settings["api_bind"] in ("127.0.0.1", "::1")
    if dev_no_auth:
        log.warning("Development mode: the API accepts unauthenticated requests on loopback")

    stop = threading.Event()

    def on_signal(signum, _frame):
        log.info("signal %s: stopping", signum)
        stop.set()
        dirty.set()  # Wake the snapshot wait within the manager's stop deadline.

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)

    engine.recover()
    httpd = serve(api, settings["api_bind"], int(settings["api_port"]), dev_no_auth)
    while not stop.is_set():
        write_runtime(
            data_dir,
            {
                "version": __version__,
                "api_port": int(settings["api_port"]),
                "public_api_url": settings.get("public_api_url") or "",
                "mode": engine.mode,
                "takeover_phase": takeover.phase,
                "simulate": bool(settings.get("simulate")),
                "updated_at": time.time(),
            },
        )
        dirty.wait(5.0)
        dirty.clear()
    # The manager gives us 5 s before SIGKILL: start the radio's return, don't wait for it.
    engine.shutdown()
    httpd.shutdown()
    write_runtime(data_dir, {"version": __version__, "api_port": int(settings["api_port"]), "mode": "stopped"})
    return 0


if __name__ == "__main__":
    sys.exit(main())
