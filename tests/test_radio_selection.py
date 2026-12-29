"""Protocol-2 selection using the public dashboard and the real lease lifecycle."""

import json
from types import SimpleNamespace

import pytest

from fake_repeater import JWT
from openhop_gdfu.server import Api
from openhop_gdfu.takeover import Takeover, TakeoverError
from test_modem_duplex import Broker


def row(rid, kind="modem_usb", **fields):
    item = {"radio_id": rid, "radio_type": kind, "frequency_hz": None,
            "is_default": False, "supported": True}
    if kind in ("modem_usb", "modem_tcp"):
        item.update(gfsk_rx_capable=None, gfsk_tx_capable=None, gfsk_tx_allowed=True)
    return {**item, **fields}


def fabric(*rows):
    return {"protocol_version": 2, "radio_type": "fabric", "requires_radio_id": True,
            "radios": list(rows), "supported": True}


def test_picker_uses_running_rows_only_and_distinguishes_unknown_caps(tmp_path):
    client = Broker()
    client.info = fabric(
        row("Roof", "sx1262", is_default=True, frequency_hz=910525000),
        row("lab-2", port="private-path", token="private-token"),
        row("rx", "modem_tcp", gfsk_tx_capable=False),
        row("policy", gfsk_tx_allowed=False),
        row("missing", supported=False, reason="modem_disconnected"),
        row("kiss", "kiss", supported=False, reason="unsupported_radio"),
    )
    api = Api(SimpleNamespace(takeover=Takeover(tmp_path, client)), None, client, {}, "test")
    info = api.hardware(JWT)
    assert info["requires_radio_id"] is True and info["summary"]["radio_type"] == "fabric"
    assert info["radios"][0] == client.info["radios"][0]
    assert info["radios"][1] == row("lab-2")
    assert all(not r["supported"] and r["reason"] for r in info["radios"][2:])
    assert info["radios"][4]["reason"] == "modem_disconnected"
    assert "private-" not in json.dumps(info) and "hardware" not in info
    client.info = fabric(row("next", supported=False, reason="shared_bridge"))
    client.info.update(supported=False, reason="No available radios")
    again = api.hardware(JWT)
    assert not again["summary"]["supported"] and again["radios"][0]["radio_id"] == "next"
    assert client.calls == ["radio_lease", "radio_lease"]


class SelectedBroker(Broker):
    def __init__(self, kind="modem_usb", *, only=False):
        super().__init__()
        self.info: dict = fabric(row("Bench-A", kind, frequency_hz=910525000))
        self.hw: dict = dict(self.hw)
        if not only:
            self.info["radios"].insert(0, row("Roof", "sx1262", is_default=True))
        self.hw["radio_type"] = kind
        if kind.startswith("sx1262"):
            self.hw = {"radio_type": kind, "sx1262": {"reset_pin": 8}}
            if kind == "sx1262_ch341":
                self.hw["ch341"] = {"bus": 1, "address": 5}
            del self.grant["gfsk_tx"]
        self.grant.update(hardware=self.hw, radio_type=kind, radio_id="Bench-A", pause_all=only)
        self.posts = []
        self.owner_discovery = False

    def request(self, method, path, body=None, bearer=None, api_key=None, timeout=None):
        if method == "GET" and path == "/api/radio_lease" and api_key and not self.held:
            self.owner_discovery = api_key == self.key
        if path.endswith("/acquire"):
            assert body is not None
            self.posts.append(body.copy())
            assert api_key and api_key == self.key and not bearer
            self.calls.append("acquire")
            self.held = True
            return 200, {"success": True, "data": self.grant}
        if body:
            assert {"radio_id", "pause_all", "gfsk_tx"}.isdisjoint(body)
        return super().request(method, path, body, bearer, api_key, timeout)


@pytest.mark.parametrize("kind", ["sx1262", "sx1262_ch341", "modem_usb", "modem_tcp"])
@pytest.mark.parametrize("only,pause", [(False, False), (False, True), (True, False)])
def test_selection_for_each_transport(tmp_path, kind, only, pause):
    host = SelectedBroker(kind, only=only)
    host.grant["pause_all"] = only or pause
    t = Takeover(tmp_path, host)
    hw = t.acquire(JWT, radio_id="Bench-A", pause_all=pause)
    assert host.owner_discovery and hw == host.hw
    state = t.load()
    assert state and state["pause_all"] is (only or pause) and state["radio_id"] == "Bench-A"
    expected = {"holder": "gdfu.updater", "protocol_version": 2, "confirm_mesh_suspend": True,
                "ttl_s": 120, "radio_id": "Bench-A", "pause_all": pause}
    if kind.startswith("modem"):
        expected["gfsk_tx"] = True
    assert host.posts == [expected]
    t.renew()
    assert t.release() and not host.held and not host.key and not t.load()


@pytest.mark.parametrize("rid,pause", [(None, False), ("bench-a", False), (" Bench-A", False),
                                       (123, False), ("Bench-A", "false"), ("Bench-A", 1)])
def test_invalid_selector_has_no_side_effects(tmp_path, rid, pause):
    host = SelectedBroker()
    with pytest.raises(TakeoverError):
        Takeover(tmp_path, host).acquire(JWT, radio_id=rid, pause_all=pause)
    assert host.calls == ["radio_lease"] and not host.key


@pytest.mark.parametrize("action", ["acquire", "renew"])
@pytest.mark.parametrize("field,value", [
    ("radio_id", "Roof"), ("radio_id", None), ("pause_all", 0), ("pause_all", True),
    ("radio_type", "modem_tcp"), ("hardware", {}), ("gfsk_tx", False),
])
def test_unconfirmed_selection_releases_without_using_the_device(tmp_path, action, field, value):
    host = SelectedBroker()
    t = Takeover(tmp_path, host)
    if action == "renew":
        t.acquire(JWT, radio_id="Bench-A")
    host.grant[field] = value
    with pytest.raises(TakeoverError):
        t.renew() if action == "renew" else t.acquire(JWT, radio_id="Bench-A")
    assert t.release() and not t.load() and not host.sent and not host.key
    assert host.calls.count("release") == 1


@pytest.mark.parametrize("kind", ["modem_usb", "modem_tcp", "sx1262", "sx1262_ch341"])
def test_dashboard_enters_selected_endpoint_and_clears_scope_on_exit(tmp_path, kind):
    import urllib.error
    import urllib.request

    from helpers import make_package
    from openhop_gdfu.engine import GdfuEngine
    from openhop_gdfu.firmware import parse_package
    from openhop_gdfu.server import serve
    from openhop_gdfu.sim import SimRadio
    from test_modem_duplex import wait_for

    host = SelectedBroker(kind)
    host.info["radios"].append(row("noTX", gfsk_tx_capable=False))
    native = []

    def factory(hw):
        native.append(hw)
        return SimRadio([])

    t = Takeover(tmp_path, host)
    eng = GdfuEngine({}, t, factory)
    server = serve(Api(eng, None, host, {}, "test"), "127.0.0.1", 0, dev_no_auth=True)

    def call(path, payload=None):
        body = json.dumps(payload).encode() if payload is not None else None
        req = urllib.request.Request(f"http://127.0.0.1:{server.server_port}/api/{path}", body,
                                     headers={"Authorization": f"Bearer {JWT}", "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=3) as response:
            return json.load(response)["data"]

    try:
        for invalid in ({}, {"radio_id": "noTX"}, {"radio_id": "Bench-A", "pause_all": 1}):
            with pytest.raises(urllib.error.HTTPError) as err:
                call("mode/enter", invalid)
            assert err.value.code == 409 and not host.key and eng.mode == "off"
        modem = kind.startswith("modem")
        if modem:
            with pytest.raises(urllib.error.HTTPError):
                call("mode/enter", {"radio_id": "Bench-A", "tx_power": 12})
            host.feed(host.target.beacon())
        original_profile = eng.profile
        call("mode/enter", {"radio_id": "Bench-A", "profile": 3})
        wait_for(lambda: eng.mode != "entering")
        assert eng.mode == "ready", eng.error
        assert host.posts[0]["pause_all"] is False
        assert native == ([] if modem else [host.hw])
        status = call("status")
        assert status["radio_id"] == "Bench-A" and status["pause_all"] is False
        assert status["radio_type"] == kind and status["modem"] is modem
        assert not any(word in json.dumps(status) for word in ("test-principal", "test-lease"))
        assert call("hardware")["summary"]["radio_type"] == kind
        if modem:
            wait_for(lambda: host.target.target_id in eng.targets)
            raw, image = make_package(640)
            eng.flash(host.target.target_id, parse_package("demo.zip", raw))
            wait_for(lambda: eng.mode != "flashing")
            assert eng.job["state"] == "done" and host.target.flashed == image
        call("mode/exit", {})
        wait_for(lambda: eng.mode == "off")
        assert not host.held and not host.key and not t.load()
        assert call("status")["radio_id"] is None and call("hardware")["requires_radio_id"]
        if modem:
            assert eng.profile == original_profile  # Do not retune the next native selection.
    finally:
        server.shutdown()
        server.server_close()
        eng.shutdown()


def test_standalone_modem_usb_has_no_selection_or_native_open(tmp_path):
    from openhop_gdfu.engine import GdfuEngine
    from test_modem_duplex import wait_for

    host = Broker()
    host.info["radio_type"] = host.hw["radio_type"] = host.grant["radio_type"] = "modem_usb"
    t = Takeover(tmp_path, host)

    def no_direct(_):
        raise AssertionError("direct modem access")

    eng = GdfuEngine({}, t, no_direct)
    try:
        host.feed(host.target.beacon())
        eng.enter(JWT)
        wait_for(lambda: eng.mode != "entering")
        assert eng.mode == "ready" and eng.modem and eng.profile == 3
        assert eng.status()["radio_id"] is None and not host.sent
        wait_for(lambda: host.target.target_id in eng.targets)
        t.renew()
    finally:
        eng.shutdown()
    assert not host.held and not host.key


def test_ch341_close_before_handback_including_partial_open():
    from openhop_gdfu.radio import Sx1262Gfsk

    events = []
    link = Sx1262Gfsk({"radio_type": "sx1262_ch341"})
    link._transport = SimpleNamespace(_ch341=SimpleNamespace(close=lambda: events.append("bridge")))
    link._radio = SimpleNamespace(cleanup=lambda: events.append("radio"))
    link.close()
    link.close()
    assert events == ["radio", "bridge"]
    link._transport = SimpleNamespace(_ch341=SimpleNamespace(close=lambda: events.append("partial")))
    link.close()
    assert events[-1] == "partial"


@pytest.mark.parametrize("failure", ["rx_only", "gone", "duplicate", "busy", "type_change"])
def test_owner_discovery_rechecks_dashboard_choice_before_borrow(tmp_path, monkeypatch, failure):
    host = SelectedBroker()
    request = host.request

    def changed(method, path, **kwargs):
        if method == "GET" and kwargs.get("api_key") and path == "/api/radio_lease":
            rows = host.info["radios"]
            if failure == "rx_only":
                rows[1]["gfsk_tx_capable"] = False
            elif failure == "gone":
                rows.pop()
            elif failure == "duplicate":
                rows.append(rows[1])
            elif failure == "type_change":
                rows[1]["radio_type"] = "modem_tcp"
            else:
                return 200, {"success": True, "data": {**host.info, "state": "leased"}}
        return request(method, path, **kwargs)

    monkeypatch.setattr(host, "request", changed)
    t = Takeover(tmp_path, host)
    with pytest.raises(TakeoverError):
        t.acquire(JWT, radio_id="Bench-A")
    assert not t.load() and not host.posts and not host.key and "release" not in host.calls


@pytest.mark.parametrize("kind", ["sx1262", "sx1262_ch341", "modem_usb", "modem_tcp"])
def test_changed_frequency_during_grant_is_not_the_selected_radio(tmp_path, kind):
    host = SelectedBroker(kind)
    host.hw["radio"] = {"frequency": 433000000}
    t = Takeover(tmp_path, host)
    with pytest.raises(TakeoverError):
        t.acquire(JWT, radio_id="Bench-A")
    assert not host.held and not host.key


def test_dedicated_bridge_required_on_fabric(tmp_path):
    host = SelectedBroker("sx1262_ch341")
    host.hw["ch341"] = {"serial_number": "   "}
    t = Takeover(tmp_path, host)
    with pytest.raises(TakeoverError):
        t.acquire(JWT, radio_id="Bench-A")
    assert not host.held and not host.key


def test_recovery_never_switches_native_endpoint(tmp_path):
    host = SelectedBroker("sx1262")
    t = Takeover(tmp_path, host)
    t.acquire(JWT, radio_id="Bench-A")
    state = t.load()
    assert state
    state.update(phase="entering")
    t._save(state)
    host.grant["radio_id"] = "Roof"
    with pytest.raises(TakeoverError):
        t.resume_entry(state)
    assert "renew" not in host.calls and t.release() and not host.key


@pytest.mark.parametrize("kind", ["modem_tcp", "modem_usb"])
def test_fabric_presets_bound_to_selected_radio(tmp_path, kind):
    host = SelectedBroker(kind)
    presets = [{"preset": 2, "frequency_hz": 864100000}, host.hw["gfsk_rx"]]
    host.info["radios"][-1]["gfsk_presets"] = presets
    host.hw["gfsk_rx"] = presets[0]
    t = Takeover(tmp_path, host)
    api = Api(SimpleNamespace(takeover=t), None, host, {}, "test")
    assert api.hardware(JWT)["radios"][-1]["gfsk_presets"] == presets
    with pytest.raises(TakeoverError):
        t.acquire(JWT, profile=1, radio_id="Bench-A")
    t.acquire(JWT, profile=2, radio_id="Bench-A")
    assert host.posts[0]["gfsk_preset"] == 2 and host.posts[0]["radio_id"] == "Bench-A"
    assert api.hardware(JWT)["summary"]["profile"] == 2
    t.renew()
    assert t.release()
