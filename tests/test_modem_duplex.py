"""Real engine and lease state machine, with only the Repeater service substituted."""

import json
import queue
import threading
import time

import pytest

from fake_repeater import JWT
from helpers import make_package
from openhop_gdfu import protocol as p
from openhop_gdfu.engine import GdfuEngine
from openhop_gdfu.firmware import parse_package
from openhop_gdfu.radio import RadioError
from openhop_gdfu.sim import SimulatedTarget
from openhop_gdfu.takeover import RepeaterClient, Takeover, TakeoverError


class Broker(RepeaterClient):
    def __init__(self):
        super().__init__("http://127.0.0.1:1")
        self.hw = {"radio_type": "modem_tcp", "gfsk_rx": {"preset": 3, "frequency_hz": 915000000}}
        self.info = {"supported": True, "protocol_version": 2, "radio_type": "modem_tcp",
                     "hardware": self.hw, "gfsk_tx_allowed": True}
        self.grant = {"protocol_version": 2, "holder": "gdfu.updater", "hardware": self.hw,
                      "radio_type": "modem_tcp", "gfsk_tx": True, "lease_id": "test-lease"}
        self.held = False
        self.key = None
        self.calls = []
        self.tagged = []
        self.rx = queue.Queue()
        self.target = SimulatedTarget(profile=3, erase_s=0)
        self.on_tx = None
        self.sent = []

    def request(self, method, path, body=None, bearer=None, api_key=None, timeout=None):
        op = path.split("/")[-1]
        self.calls.append(op)
        if op == "tokens" and method == "POST":
            assert bearer == JWT and not self.key
            self.key = "test-principal"
            return 200, {"success": True, "token": self.key, "token_id": 7}
        if api_key is not None:
            assert self.key and api_key == self.key and not bearer
        else:
            assert bearer == JWT and op == "radio_lease"
        if method == "DELETE":
            assert not self.held and op == "7"
            self.key = None
            return 200, {"success": True}
        if op == "radio_lease":
            data = {**self.info, "state": "leased" if self.held else "idle"}
            if self.held and api_key:
                data["expires_at"] = time.time() + 120
                data.update(self.grant)
        elif op == "stats":
            return 200, {"radio_status": "leased" if self.held else "ok"}
        elif op == "acquire":
            assert body == {"holder": "gdfu.updater", "protocol_version": 2, "ttl_s": 120,
                            "confirm_mesh_suspend": True, "gfsk_tx": True, **getattr(self, "expected", {})}
            self.held = True
            data = self.grant
        else:
            assert self.held and body and body["lease_id"] == "test-lease" and method == "POST"
            if op == "renew":
                assert body["ttl_s"] == 120
                data = self.grant
            elif op == "release":
                assert body["radio_closed"] is True
                self.held = False
                data = {"state": "idle", "radio_status": "ok", "released": True}
            else:
                return self.packet(op, body, timeout)
        return 200, {"success": True, "data": data}

    def packet(self, op, body, timeout):
        if op == "gfsk_rx":
            assert set(body) == {"lease_id"}
            try:
                return self.rx.get(timeout=0.025)
            except queue.Empty:
                return 200, {"success": True, "data": {"packet": None}}
        assert op == "gfsk_tx" and set(body) == {"lease_id", "tag", "packet"} and timeout >= 10
        self.tagged.append(body["tag"])
        frame = p.decode(bytes.fromhex(body["packet"]))
        self.sent.append(frame)
        if self.on_tx:
            result = self.on_tx(frame)
            if result is not None:
                return result
        reply = self.target.handle(frame)
        if reply:
            self.feed(reply)  # Early ACK arrives before the HTTP completion.
        return 200, {"success": True, "data": {"status": 0, "tag": body["tag"], "rearm_us": None}}

    def feed(self, frame):
        self.rx.put((200, {"success": True, "data": {"packet": frame.encode().hex(), "rssi": -41.5}}))


@pytest.fixture
def broker(tmp_path):
    return Takeover(tmp_path, Broker())


def test_duplex_uses_one_temporary_principal_and_returns_before_revocation(broker):
    assert broker.inspect(JWT)["summary"]["supported"]
    assert broker.acquire(JWT) == broker.client.hw
    assert broker.load()["gfsk_tx"] is True
    broker.renew()
    assert broker.release() and not broker.load()
    assert broker.client.calls[-3:] == ["renew", "release", "7"]


@pytest.mark.parametrize("field,value", [
    ("gfsk_tx_allowed", False), ("gfsk_tx_allowed", 1), ("radio_type", "modem_usb"),
    ("hardware", {"radio_type": "modem_tcp", "gfsk_rx": {"preset": 2, "frequency_hz": 864100000}}),
    ("state", "leased"),
])
def test_ineligible_before_token(broker, field, value):
    if field == "state":
        broker.client.held = True
    else:
        broker.client.info[field] = value
    with pytest.raises(TakeoverError):
        broker.acquire(JWT)
    assert broker.client.calls == ["radio_lease"]


@pytest.mark.parametrize("value", [False, 1, None])
def test_never_treat_policy_or_rx_only_grant_as_tx(broker, value):
    if value is None:
        del broker.client.grant["gfsk_tx"]
    else:
        broker.client.grant["gfsk_tx"] = value
    with pytest.raises(TakeoverError):
        broker.acquire(JWT)
    assert broker.client.calls[-2:] == ["release", "7"]
    assert not broker.load() and not broker.client.key

def wait_for(predicate, timeout=3):
    until = time.monotonic() + timeout
    while time.monotonic() < until:
        if predicate():
            return
        time.sleep(0.01)
    pytest.fail("timed out waiting for engine transition")


@pytest.fixture
def engine(broker):
    def no_native(hw):
        raise AssertionError("must not open native hardware for a modem")

    e = GdfuEngine({}, broker, no_native)
    try:
        yield e
    finally:
        e.shutdown()


def start(engine, broker):
    service = broker.client
    service.feed(service.target.beacon())
    engine.enter(JWT)
    wait_for(lambda: engine.mode != "entering")
    assert engine.mode == "ready", engine.error
    wait_for(lambda: service.target.target_id in engine.targets)
    assert not service.sent  # Discovery is passive.
    return service


def test_complete_transfer_early_ack_and_multiple_jobs_share_tag_space(engine, broker):
    service = start(engine, broker)
    status = engine.status()
    assert status["modem"] and status["profile"] == 3 and status["tx_power"] is None
    assert status["targets"][0]["rssi"] == -41.5
    with pytest.raises(TakeoverError):
        engine.update_settings(2, 20)
    for length in (640, 1024):
        service.target.booted = False
        raw, image = make_package(length)
        engine.flash(service.target.target_id, parse_package("test.zip", raw))
        wait_for(lambda: engine.mode != "flashing")
        assert engine.job["state"] == "done" and service.target.flashed == image
        assert engine.job["ack_rssi"] == -41.5
    assert service.tagged == list(range(1, len(service.sent) + 1))
    assert all(f.profile == 3 for f in service.sent)
    assert [f.payload for f in service.sent if f.type == p.SET_TX_POWER] == [b"\x0a"] * 2
    assert not any(x in json.dumps(engine.status()) for x in ("test-principal", "test-lease"))
    engine.exit()
    wait_for(lambda: engine.mode == "off")
    assert service.calls[-2:] == ["release", "7"] and not broker.load()


@pytest.mark.parametrize("params", [{"profile": 2}, {"tx_power": 20}])
def test_no_local_override_before_modem_grant(engine, broker, params):
    engine.enter(JWT, **params)
    wait_for(lambda: engine.mode != "entering")
    assert engine.mode == "off" and engine.error and "tokens" not in broker.client.calls


@pytest.mark.parametrize("fault", [3, 14, 4, 16, 99, False, "wrong-tag", "bad-rearm", "timeout", "expired", "503", "missing"])
def test_unconfirmed_tx_stops_without_replay_or_abort(engine, broker, fault):
    service = start(engine, broker)

    def inject(frame):
        if frame.type != p.SET_TX_POWER:
            return None
        if fault == "timeout":
            raise TimeoutError("test-lease")
        if fault == "expired":
            return 409, {"success": False, "error_code": "lease_expired"}
        if fault == "503":
            return 503, {"success": False, "error": "test-principal", "error_code": "modem_offline"}
        if fault == "missing":
            return 200, {"success": True, "data": {}}
        return 200, {"success": True, "data": {
            "tag": 1 if fault == "wrong-tag" else 2,
            "status": 0 if isinstance(fault, str) else fault,
            "rearm_us": -1 if fault == "bad-rearm" else 700,
        }}

    service.on_tx = inject
    engine.flash(service.target.target_id, parse_package("test.zip", make_package(128)[0]))
    wait_for(lambda: engine.mode not in ("flashing", "leaving"))
    assert engine.mode == "off" and engine.job["state"] == "failed"
    assert service.tagged == [1, 2]
    assert not service.key and not broker.load()
    assert not any(x in json.dumps(engine.status()) for x in ("test-principal", "test-lease"))
    if fault in (3, 14):
        assert "busy" in engine.job["error"].lower()


def test_cancel_while_http_pending_fences_further_packets(engine, broker):
    service = start(engine, broker)
    pending, finish = threading.Event(), threading.Event()

    def hold(frame):
        if frame.type == p.DATA:
            pending.set()
            assert finish.wait(3)

    service.on_tx = hold
    engine.flash(service.target.target_id, parse_package("test.zip", make_package(256)[0]))
    try:
        assert pending.wait(2)
        engine.cancel()
        assert service.held and service.key
    finally:
        finish.set()
    wait_for(lambda: engine.mode not in ("flashing", "leaving"))
    assert engine.mode == "off" and engine.job["state"] == "cancelled"
    assert service.tagged == [1, 2, 3] and not service.key


def test_receive_loss_while_listening_releases_without_tx(engine, broker):
    service = start(engine, broker)
    service.rx.put((404, {"success": False, "error_code": "lease_not_found"}))
    wait_for(lambda: engine.mode == "off", 1)
    assert not service.tagged and not service.key and not broker.load()


def test_renewal_cannot_downgrade_live_modem(engine, broker):
    service = start(engine, broker)
    service.grant["gfsk_tx"] = False
    engine._renew_lease()
    assert engine.mode == "off" and not service.key


def test_no_ack_is_not_success_and_retry_uses_new_tag(engine, broker, monkeypatch):
    service = start(engine, broker)
    monkeypatch.setattr(p, "start_ack_timeout_ms", lambda _: 70)

    def omit_first_reply(frame):
        if len(service.sent) == 1:
            # A different session must not satisfy the transfer.
            service.feed(p.Frame(p.ACK, profile=3, target_id=frame.target_id, session_id=0))
            return 200, {"success": True, "data": {"tag": 1, "status": 0, "rearm_us": 700}}

    service.on_tx = omit_first_reply
    engine.flash(service.target.target_id, parse_package("test.zip", make_package(128)[0]))
    wait_for(lambda: engine.mode == "ready")
    assert service.tagged[:2] == [1, 2] and service.sent[0] == service.sent[1]
    assert engine.job["state"] == "done" and engine.job["resends"] == 1


@pytest.mark.parametrize("data", [{}, {"packet": ""}, {"packet": "aa bb", "rssi": -20},
                                  {"packet": "aa", "rssi": True}, {"packet": "fg", "rssi": -31},
                                  {"packet": "a"}, {"packet": "12" * 256}, {"packet": "ff", "rssi": float("nan")}])
def test_malformed_rx_fails_closed(broker, data):
    from openhop_gdfu.modem import LeasedModem

    broker.acquire(JWT)
    link = LeasedModem(broker)
    link.open()
    broker.client.rx.put((200, {"success": True, "data": data}))
    with pytest.raises(RadioError):
        link.recv(0.2, want_rssi=True)
    link.close()
    assert broker.release()


def test_tag_limit_and_frame_bounds(broker):
    from openhop_gdfu.modem import LeasedModem

    broker.acquire(JWT)
    link = LeasedModem(broker)
    link.open()
    for invalid in (b"", bytes(256)):
        with pytest.raises(RadioError):
            link.send(invalid)
    link._tag = 65534
    link.send(broker.client.target.beacon().encode())
    with pytest.raises(RadioError):
        link.send(broker.client.target.beacon().encode())
    assert broker.client.tagged == [65535]
    link.close()
    assert broker.release()


def test_lost_release_reconciles_as_same_owner_without_second_release(broker, monkeypatch):
    broker.acquire(JWT)
    request = broker.client.request

    def lost(method, path, **kw):
        response = request(method, path, **kw)
        if path.endswith("/release"):
            raise OSError("reply lost")
        return response

    monkeypatch.setattr(broker.client, "request", lost)
    assert broker.release() and not broker.load()
    assert broker.client.calls[-4:] == ["release", "radio_lease", "stats", "7"]


def test_modem_shutdown_retains_key_until_healthy_return(engine, broker, monkeypatch):
    service = start(engine, broker)
    request = service.request

    def offline(method, path, **kw):
        if path.endswith("/release"):
            return 503, {"success": False, "error_code": "restore_failed"}
        return request(method, path, **kw)

    monkeypatch.setattr(service, "request", offline)
    engine.shutdown()
    assert broker.phase == "restoring" and service.key and service.held
    monkeypatch.setattr(service, "request", request)
    recovered = Takeover(engine.takeover.path.rsplit("/", 1)[0], service)
    assert recovered.release() and not recovered.load() and not service.key


def test_interrupted_modem_entry_releases_instead_of_resuming(engine, broker):
    broker.acquire(JWT)
    state = broker.load()
    state.pop("lease_id")
    state.update(phase="entering")
    broker._save(state)
    engine.recover()
    wait_for(lambda: engine.mode == "off")
    assert broker.client.calls[-3:] == ["radio_lease", "release", "7"]


def test_cancel_during_listening_does_not_disable_rx(engine, broker):
    service = start(engine, broker)
    engine.cancel()
    service.feed(service.target.beacon())
    wait_for(lambda: engine.targets[service.target.target_id]["count"] == 2)
    assert engine.mode == "ready" and not service.sent


def test_downgrade_or_missing_active_journal_fences_tx(broker):
    from openhop_gdfu.modem import LeasedModem

    broker.acquire(JWT)
    radio = LeasedModem(broker)
    radio.open()
    state = broker.load()
    broker._save({**state, "lease_id": "another"})
    with pytest.raises(RadioError):
        radio.send(b"one")
    assert not broker.client.tagged
    broker._save(state)
    assert broker.release()


@pytest.mark.parametrize("path,body", [
    ("settings", {"tx_power": 20}), ("mode/enter", {"profile": 1}),
    ("mode/enter", {"profile": 3, "tx_power": 10}),
])
def test_http_rejects_modem_override_before_entry(engine, broker, path, body):
    import urllib.error
    import urllib.request

    from openhop_gdfu.server import Api, serve

    app = Api(engine, None, broker.client, {}, "test")
    server = serve(app, "127.0.0.1", 0, dev_no_auth=True)
    try:
        request = urllib.request.Request(
            f"http://127.0.0.1:{server.server_port}/api/{path}", json.dumps(body).encode(),
            headers={"Authorization": f"Bearer {JWT}", "Content-Type": "application/json"},
        )
        with pytest.raises(urllib.error.HTTPError) as err:
            urllib.request.urlopen(request, timeout=3)
        assert err.value.code == 409
        assert engine.mode == "off" and broker.client.calls == ["radio_lease"]
    finally:
        server.shutdown()
        server.server_close()


def test_stop_or_replacement_during_rx_discards_response(broker, monkeypatch):
    from openhop_gdfu.modem import LeasedModem

    broker.acquire(JWT)
    radio = LeasedModem(broker)
    radio.open()
    state = broker.load()

    def replace_during_poll(*args):
        broker._save({**state, "phase": "restoring"})
        return 200, {"success": True, "data": {"packet": "ab", "rssi": -41}}

    monkeypatch.setattr(broker.client, "packet", replace_during_poll)
    with pytest.raises(RadioError):
        radio.recv(0.2)
    radio.close()
    assert broker.release()


def test_no_modem_tx_after_failed_renewal_begins_teardown(engine, broker):
    service = start(engine, broker)
    service.grant["gfsk_tx"] = False
    engine._renew_lease()
    with pytest.raises(TakeoverError):
        engine.flash(service.target.target_id, parse_package("test.zip", make_package(128)[0]))
    assert not service.sent


def test_discovery_keeps_wrong_preset_unsupported_without_inventing_915(broker):
    broker.client.hw["gfsk_rx"]["preset"] = 2
    info = broker.inspect(JWT)
    assert not info["summary"]["supported"]
    assert info["hardware"]["gfsk_rx"]["preset"] == 2


def test_reject_changed_grant_and_hide_unrelated_modem_fields(broker):
    broker.client.hw["modem_tcp"] = {"host": "never-contact.invalid", "token": "not-for-plugin"}
    broker.client.hw["gfsk_rx"]["extra"] = "private"
    info = broker.inspect(JWT)
    assert "not-for-plugin" not in json.dumps(info) and "private" not in json.dumps(info)
    broker.client.grant["hardware"] = {"radio_type": "sx1262", "sx1262": {}}
    with pytest.raises(TakeoverError):
        broker.acquire(JWT)
    assert not broker.client.key and not broker.load()


def test_no_busy_replay_and_next_explicit_send_uses_new_tag(broker):
    from openhop_gdfu.modem import LeasedModem

    broker.acquire(JWT)
    link = LeasedModem(broker)
    link.open()
    broker.client.on_tx = lambda _: (200, {"success": True, "data": {"status": 3, "tag": 1, "rearm_us": None}})
    with pytest.raises(RadioError, match="busy"):
        link.send(broker.client.target.beacon().encode())
    assert broker.client.tagged == [1]
    broker.client.on_tx = None
    link.send(broker.client.target.beacon().encode())
    assert broker.client.tagged == [1, 2]
    link.close()
    assert broker.release()


@pytest.mark.parametrize("status,kind", [(0x03, "ModemRadioBusy"), (0x0E, "ModemChannelBusy")])
def test_busy_is_structured_and_only_consumes_one_tag(broker, status, kind):
    from openhop_gdfu.modem import LeasedModem

    broker.acquire(JWT)
    link = LeasedModem(broker)
    link.open()
    broker.client.on_tx = lambda _: (200, {"success": True, "data": {
        "status": status, "tag": 1, "rearm_us": None,
    }})
    with pytest.raises(RadioError) as info:
        link.send(broker.client.target.beacon().encode())
    assert type(info.value).__name__ == kind
    assert (info.value.status, info.value.tag) == (status, 1)
    assert f"0x{status:02X}" in str(info.value) and "tag=1" in str(info.value)
    assert broker.client.tagged == [1]
    link.close()
    assert broker.release()


@pytest.fixture(params=("modem_tcp", "modem_usb"))
def modem(request, engine, broker):
    for view in (broker.client.info, broker.client.hw, broker.client.grant):
        view["radio_type"] = request.param
    return start(engine, broker)


@pytest.mark.parametrize("kind", ["modem_tcp", "modem_usb"])
@pytest.mark.parametrize("power", [10, 17, 22])
def test_modem_target_power_from_plugin_settings(tmp_path, broker, kind, power):
    from openhop_gdfu.service import load_settings

    for view in (broker.client.info, broker.client.hw, broker.client.grant):
        view["radio_type"] = kind
    (tmp_path / "config.json").write_text(json.dumps({"default_tx_power": power}))
    engine = GdfuEngine(load_settings(tmp_path), broker, lambda hw: None)
    try:
        modem = start(engine, broker)
        assert engine.status()["default_tx_power"] == power and engine.status()["tx_power"] is None
        image = flash_image(engine, modem)
        wait_for(lambda: engine.mode != "flashing")
        assert engine.job["state"] == "done" and modem.target.flashed == image
        assert [f.type for f in modem.sent[:3]] == [p.START, p.SET_TX_POWER, p.DATA]
        assert modem.sent[1].payload == bytes([power])
    finally:
        engine.shutdown()


@pytest.mark.parametrize("power", [9, 23, 10.5, True])
def test_invalid_modem_target_setting_blocks_start(modem, engine, power):
    engine.default_tx_power = power
    with pytest.raises(ValueError, match="Target TX power"):
        flash_image(engine, modem)
    assert engine.mode == "ready" and engine.job is None and not modem.sent


def tx_result(service, status, **changes):
    data = {"tag": service.tagged[-1], "status": status, "rearm_us": None}
    return 200, {"success": True, "data": {**data, **changes}}


def flash_image(engine, modem):
    raw, image = make_package(512)
    engine.flash(modem.target.target_id, parse_package("test.zip", raw))
    return image


def test_image_busy_recovers_without_advancing_or_counting_rf_resends(modem, engine):
    attempts = []

    def inject(frame):
        if frame.type == p.DATA and frame.offset and engine.job["sent"] == 192:
            attempts.append((time.monotonic(), frame.encode(), modem.tagged[-1], engine.job.copy()))
            if len(attempts) <= 3:
                return tx_result(modem, (3, 14, 3)[len(attempts) - 1])

    modem.on_tx = inject
    image = flash_image(engine, modem)
    wait_for(lambda: engine.mode not in ("flashing", "leaving"))
    job = engine.status()["job"]
    assert job["state"] == "done", job["error"]
    assert modem.target.flashed == image
    assert [tag for _, _, tag, _ in attempts] == [5, 6, 7, 8]
    assert len({raw for _, raw, _, _ in attempts}) == 1
    for prev, cur, delay in zip(attempts, attempts[1:], (0.1, 0.2, 0.4)):
        assert cur[0] - prev[0] >= delay - 0.002
    assert [(j["sent"], j["percent"], j["frames"]) for *_, j in attempts] == [(192, 37, 1)] * 4
    assert job["sent"] == 512 and job["percent"] == 100 and job["frames"] == 3
    assert job["modem_busy_retries"] == 3 and job["resends"] == job["lost_frames"] == 0
    log = "\n".join(l["msg"] for l in engine.status()["log"])
    assert "ERR_RADIO_BUSY" in log and "ERR_CHANNEL_BUSY" in log
    assert "0x0E" in log and "tag=6" in log and "seq=4" in log and "image_offset=192" in log
    assert "192/512" in log and "37%" in log
    assert "test-lease" not in log and "test-principal" not in log
    engine.exit()
    wait_for(lambda: engine.mode == "off")
    assert not modem.key and modem.calls[-2:] == ["release", "7"]


def wait_for_cleanup(engine, modem):
    wait_for(lambda: engine.mode not in ("flashing", "leaving"))
    assert engine.mode == "off" and not modem.held and not modem.key
    assert not engine.takeover.load() and modem.calls[-2:] == ["release", "7"]
    assert not any(f.type == p.ABORT for f in modem.sent)


@pytest.mark.parametrize("stop", ["expired", "new-owner", "changed-radio", "rx-only", "session", "hard-limit", "cancel"])
def test_busy_backoff_checks_authority_before_retry(engine, modem, monkeypatch, stop):
    # Stop after receiving a real busy result but before the next request.
    modem.on_tx = lambda f: tx_result(modem, 14) if f.type == p.DATA and f.offset else None
    entered, resume = threading.Event(), threading.Event()
    original_wait = engine._cancel_job.wait

    def wait(delay):
        assert delay == 0.1
        entered.set()
        assert resume.wait(2)
        return original_wait(0)

    monkeypatch.setattr(engine._cancel_job, "wait", wait)
    flash_image(engine, modem)
    try:
        assert entered.wait(2)
        if stop == "expired":
            modem.grant["expires_at"] = time.time() - 1
        elif stop == "new-owner":
            modem.grant["lease_id"] = "other"
        elif stop == "changed-radio":
            modem.grant["radio_id"] = "other-radio"
        elif stop == "rx-only":
            modem.grant["gfsk_tx"] = False
        elif stop == "session":
            monkeypatch.setattr(p, "SESSION_TIMEOUT_MS", 0)
        elif stop == "hard-limit":
            engine.entered_at = time.time() - engine.max_session_s - 1
        else:
            engine.cancel()
    finally:
        resume.set()
    wait_for_cleanup(engine, modem)
    assert modem.tagged == [1, 2, 3, 4]
    assert engine.job["sent"] == engine.job["modem_busy_retries"] == engine.job["resends"] == 0
    assert engine.job["state"] == ("cancelled" if stop == "cancel" else "failed")


@pytest.mark.parametrize("codes", [(3, 3, 3, 3), (14, 14, 14, 14), (3, 14, 3, 14)])
def test_persistent_busy_exhausts_one_budget_with_exact_diagnostics(engine, modem, codes):
    statuses = iter(codes)

    def reject(frame):
        if frame.type == p.DATA and frame.offset and engine.job["sent"] == 192:
            return tx_result(modem, next(statuses))

    modem.on_tx = reject
    flash_image(engine, modem)
    wait_for_cleanup(engine, modem)
    j = engine.status()["job"]
    assert j["state"] == "failed" and "exhausted" in j["error"]
    assert j["modem_busy_retries"] == 3 and j["resends"] == 0
    assert j["sent"] == 192 and j["frames"] == 1 and j["lost_frames"] == 0
    assert modem.tagged == list(range(1, 9)) and len({f.encode() for f in modem.sent[-4:]}) == 1
    code = "ERR_RADIO_BUSY" if codes[-1] == 3 else "ERR_CHANNEL_BUSY"
    assert j["last_modem_busy"] == {
        "status": codes[-1], "code": code, "tag": 8, "frame": "DATA", "sequence": 4,
        "offset": modem.sent[-1].offset, "image_offset": 192, "sent": 192, "total": 512,
        "percent": 37, "frame_retries": 3,
    }
    assert all(s in j["error"] for s in [code, f"0x{codes[-1]:02X}", "tag=8", "seq=4", "image_offset=192"])
    assert any("RF resends: 0" in l["msg"] and "modem busy retries: 3" in l["msg"] for l in engine.logs)


@pytest.mark.parametrize("exhaust", [False, True])
def test_busy_budget_survives_a_missing_rf_ack(engine, modem, exhaust):
    attempts = []

    def inject(frame):
        if frame.type == p.DATA and frame.offset and engine.job["sent"] == 0:
            attempts.append(frame.encode())
            if len(attempts) == 2:
                # Local completion with a lost ACK. The target already wrote this chunk.
                modem.target.handle(frame)
                return tx_result(modem, 0)
            if len(attempts) < 5 or exhaust:
                return tx_result(modem, 3)

    modem.on_tx = inject
    image = flash_image(engine, modem)
    wait_for(lambda: engine.mode not in ("flashing", "leaving"))
    j = engine.job
    assert len(attempts) == 5 and len(set(attempts)) == 1
    assert j["modem_busy_retries"] == 3
    if exhaust:
        wait_for_cleanup(engine, modem)
        assert j["state"] == "failed" and j["sent"] == j["resends"] == 0
    else:
        assert j["state"] == "done" and modem.target.flashed == image
        assert j["resends"] == j["lost_frames"] == 1
        assert any("RF resends: 1" in l["msg"] and "modem busy retries: 3" in l["msg"] for l in engine.logs)


@pytest.mark.parametrize("status", [3, 14])
@pytest.mark.parametrize("seq", [0, 1, 2, 6], ids=["start", "control", "init-data", "finish"])
def test_non_image_busy_never_retries(engine, modem, status, seq):
    modem.on_tx = lambda f: tx_result(modem, status) if f.sequence == seq else None
    flash_image(engine, modem)
    wait_for_cleanup(engine, modem)
    j = engine.job
    assert j["state"] == "failed" and j["resends"] == j["modem_busy_retries"] == 0
    assert j["last_modem_busy"]["image_offset"] is None
    assert j["last_modem_busy"]["status"] == status
    assert j["last_modem_busy"]["sequence"] == seq
    assert modem.tagged == list(range(1, seq + 2))
    assert modem.sent[-1].type == {0: p.START, 1: p.SET_TX_POWER, 2: p.DATA, 6: p.FINISH}[seq]
    assert not modem.sent[-1].offset


@pytest.mark.parametrize("fault", [
    "stale-tag", "missing-tag", "tag-bool", "bad-type", "busy-with-timing", "missing-rearm",
    "timeout", "lost", "expired", "unavailable", "http-busy", "bad-ack", "nack", 4, 16, 99,
])
def test_no_replay_after_uncertain_image_result_or_nack(engine, modem, fault):
    def inject(f):
        if f.sequence != 3:
            return None
        if modem.tagged[-1] == 4:
            return tx_result(modem, 14)
        if fault == "timeout":
            raise TimeoutError("test-lease")
        if fault == "lost":
            return 200, {"success": True, "data": {}}
        if fault in ("expired", "unavailable", "http-busy"):
            code = {"expired": "lease_expired", "http-busy": "lease_busy", "unavailable": "modem_offline"}[fault]
            return 503 if fault == "unavailable" else 409, {"success": False, "error_code": code}
        if fault in ("bad-ack", "nack"):
            modem.feed(modem.target._reply(f, ok=fault == "bad-ack", offset=0 if fault == "bad-ack" else p.NACK_BUSY))
            return tx_result(modem, 0)
        data = {"tag": 5, "status": 3, "rearm_us": None}
        if fault == "stale-tag":
            data["tag"] = 4
        elif fault == "tag-bool":
            data["tag"] = True
        elif fault == "bad-type":
            data["status"] = 3.0
        elif fault == "busy-with-timing":
            data["rearm_us"] = 700
        elif fault in ("missing-tag", "missing-rearm"):
            del data["tag" if fault == "missing-tag" else "rearm_us"]
        else:
            data["status"] = fault
        return 200, {"success": True, "data": data}

    modem.on_tx = inject
    flash_image(engine, modem)
    wait_for_cleanup(engine, modem)
    j = engine.job
    assert j["state"] == "failed" and j["sent"] == j["percent"] == j["resends"] == j["frames"] == 0
    assert j["modem_busy_retries"] == 1 and modem.tagged == [1, 2, 3, 4, 5]
    assert not any(x in json.dumps(engine.status()) for x in ("test-principal", "test-lease"))


def test_backoff_is_interruptible(engine, modem, monkeypatch):
    from openhop_gdfu import engine as module

    monkeypatch.setattr(module, "MODEM_BUSY_BACKOFF_S", (8.0,))
    modem.on_tx = lambda f: tx_result(modem, 3) if f.type == p.DATA and f.offset else None
    flash_image(engine, modem)
    wait_for(lambda: any("retry 1/1" in l["msg"] for l in engine.logs))
    engine.cancel()
    wait_for_cleanup(engine, modem)
    assert engine.job["state"] == "cancelled" and engine.job["modem_busy_retries"] == 0
    assert modem.tagged == [1, 2, 3, 4]


def test_retries_survive_first_and_last_image_frame_contention(engine, modem):
    seen = set()

    def inject(frame):
        if frame.type == p.DATA and frame.offset and frame.sequence not in seen:
            seen.add(frame.sequence)
            return tx_result(modem, 14)

    modem.on_tx = inject
    image = flash_image(engine, modem)
    wait_for(lambda: engine.mode not in ("flashing", "leaving"))
    assert modem.target.flashed == image
    assert seen == {3, 4, 5} and engine.job["modem_busy_retries"] == 3
    assert engine.job["resends"] == 0 and engine.job["sent"] == 512
    modem.on_tx = None
    modem.target.booted = False
    flash_image(engine, modem)
    wait_for(lambda: engine.mode != "flashing")
    assert engine.job["state"] == "done" and not engine.job["modem_busy_retries"]
    assert engine.job["last_modem_busy"] is None and modem.tagged == list(range(1, len(modem.sent) + 1))

PRESETS = [{"preset": i, "frequency_hz": hz} for i, hz in enumerate((433175000, 864100000, 915000000), 1)]


@pytest.mark.parametrize("kind", ["modem_usb", "modem_tcp"])
@pytest.mark.parametrize("profile", [1, 2, 3, None])
def test_selected_modem_transfer(engine, broker, kind, profile):
    host = broker.client
    selected = profile or 3
    host.info["radio_type"] = host.hw["radio_type"] = host.grant["radio_type"] = kind
    host.hw["gfsk_presets"] = PRESETS
    host.expected = {"gfsk_preset": selected}
    host.grant["hardware"] = {"radio_type": kind, "gfsk_rx": PRESETS[selected - 1]}
    host.target = SimulatedTarget(profile=selected, erase_s=0)
    host.feed(host.target.beacon())
    engine.enter(JWT, profile=profile)
    wait_for(lambda: engine.mode != "entering")
    assert engine.mode == "ready", engine.error
    wait_for(lambda: host.target.target_id in engine.targets)
    assert engine.status()["profile"] == selected
    broker.renew()
    broker.check_modem_retry(broker.load())
    raw, image = make_package(640)
    engine.flash(host.target.target_id, parse_package("test.zip", raw))
    wait_for(lambda: engine.mode != "flashing")
    assert engine.job["state"] == "done" and host.target.flashed == image
    assert all(frame.profile == selected for frame in host.sent)
    assert [f.payload for f in host.sent if f.type == p.SET_TX_POWER] == [b"\x0a"]


@pytest.mark.parametrize("bad", [True, 1.0, "1", 0, 4, [], {}])
def test_invalid_modem_selection(broker, bad):
    broker.client.hw["gfsk_presets"] = PRESETS
    with pytest.raises(TakeoverError):
        broker.acquire(JWT, profile=bad)
    assert "tokens" not in broker.client.calls


@pytest.mark.parametrize("options", [None, [], PRESETS[1:], [*PRESETS, PRESETS[0]],
                                     [{"preset": True, "frequency_hz": 433175000}],
                                     [{"preset": 1, "frequency_hz": 915000000}]])
def test_no_unadvertised_preset(broker, options):
    broker.client.hw["gfsk_presets"] = options
    with pytest.raises(TakeoverError):
        broker.acquire(JWT, profile=1)
    assert "tokens" not in broker.client.calls


@pytest.mark.parametrize("stage", ["grant", "renew", "status"])
def test_never_accept_default_in_place_of_selection(broker, stage):
    host = broker.client
    host.hw["gfsk_presets"] = PRESETS
    host.expected = {"gfsk_preset": 1}
    if stage != "grant":
        host.grant["hardware"] = {"radio_type": "modem_tcp", "gfsk_rx": PRESETS[0]}
        broker.acquire(JWT, profile=1)
        host.grant["hardware"] = host.hw
    with pytest.raises(TakeoverError):
        if stage == "grant":
            broker.acquire(JWT, profile=1)
        elif stage == "renew":
            broker.renew()
        else:
            broker.check_modem_retry(broker.load())
    assert host.calls.count("acquire") == 1 and not host.sent
    assert broker.release() and not host.key
