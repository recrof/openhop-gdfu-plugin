import tempfile
import time
import unittest

import pytest

from fake_repeater import JWT, FakeRepeater
from helpers import make_package
from openhop_gdfu import protocol as p
from openhop_gdfu import takeover as tk
from openhop_gdfu import engine as eng
from openhop_gdfu.engine import GdfuEngine
from openhop_gdfu.firmware import parse_package
from openhop_gdfu.sim import SimRadio, SimulatedTarget
from openhop_gdfu.takeover import RepeaterClient, Takeover

eng.FINISH_PROBE_S = 0.8  # the simulated targets beacon every 0.2 s


def wait_for(cond, timeout=20.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.02)
    return False


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.fake = FakeRepeater()
        self.client = tk.RepeaterClient(self.fake.url)
        self.takeover = tk.Takeover(self.tmp.name, self.client)

    def tearDown(self):
        self.fake.close()
        self.tmp.cleanup()


class TakeoverTests(Base):

    def test_legacy_setting_cannot_force_a_restart(self):
        import json
        from pathlib import Path
        from openhop_gdfu.service import load_settings

        path = Path(self.tmp.name) / "config.json"
        for value in ("restart", "auto", "lease"):
            config = {"takeover": value, "api_port": 8200}
            path.write_text(json.dumps(config))
            settings = load_settings(self.tmp.name)
            self.assertNotIn("takeover", settings)
            self.assertEqual(settings["api_port"], 8200)
            self.assertEqual(json.loads(path.read_text()), config)

    def test_old_restart_journal_is_preserved_without_touching_repeater(self):
        state = {"phase": "active", "method": "restart", "token": "old", "token_id": 7}
        self.takeover._save(state)
        self.assertFalse(self.takeover.release())
        self.assertEqual(self.takeover.load(), state)
        self.assertEqual(self.fake.calls, [])

    def test_missing_lease_api_refuses_without_touching_config_or_creating_a_token(self):
        self.fake.support_lease = False
        with self.assertRaisesRegex(tk.TakeoverError, "protocol 2"):
            self.takeover.acquire(JWT)
        self.assertEqual(self.fake.calls, [("GET", "/api/radio_lease")])
        self.assertEqual(self.fake.tokens, {})
        self.assertIsNone(self.takeover.load())

    def test_acquire_and_release_leave_config_unchanged_and_revoke_token(self):
        hw = self.takeover.acquire(JWT)
        self.assertEqual(hw["radio_type"], "sx1262")
        self.assertIsNotNone(self.fake.lease)
        self.assertEqual(self.fake.config["radio_type"], "sx1262")
        self.assertEqual(self.takeover.phase, "active")
        self.assertEqual(len(self.fake.tokens), 1)
        self.assertTrue(self.takeover.release("test"))
        self.assertIsNone(self.fake.lease)
        self.assertEqual(self.fake.config["radio_type"], "sx1262")
        self.assertEqual(self.fake.tokens, {})
        self.assertEqual(self.takeover.phase, "off")

    def test_refuses_modem_radio(self):
        self.fake.config["radio_type"] = "modem_tcp"
        with self.assertRaisesRegex(tk.TakeoverError, "modem"):
            self.takeover.acquire(JWT)
        self.assertEqual(self.fake.tokens, {})

    def test_bad_login_is_refused(self):
        with self.assertRaises(tk.TakeoverError):
            self.takeover.acquire("wrong")


def make_engine(takeover, targets, settings=None):
    radio = SimRadio(targets=targets, beacon_interval_s=0.2)
    s = {"idle_timeout_minutes": 10, "max_session_minutes": 60, "default_profile": 2, **(settings or {})}
    return GdfuEngine(s, takeover, lambda hw: radio), radio


class EngineTests(Base):
    def test_full_flash_through_radio_lease(self):
        target = SimulatedTarget(target_id=0xA1B2C3D4, board_id=4, profile=2, erase_s=0.05)
        engine, radio = make_engine(self.takeover, [target])
        engine.enter(JWT)
        self.assertTrue(wait_for(lambda: engine.mode == "ready"), engine.error)
        self.assertIsNotNone(self.fake.lease)
        self.assertEqual(self.fake.config["radio_type"], "sx1262")
        self.assertTrue(wait_for(lambda: 0xA1B2C3D4 in engine.targets))
        raw, image = make_package(5000 * 4)
        engine.flash(0xA1B2C3D4, parse_package("t.zip", raw))
        self.assertTrue(wait_for(lambda: engine.job["state"] in ("done", "failed")))
        self.assertEqual(engine.job["state"], "done", engine.job.get("error"))
        self.assertEqual(target.flashed, image)
        self.assertEqual(engine.mode, "ready")
        types = [f.type for f in radio.sent]
        self.assertEqual(types[:3], [p.START, p.SET_TX_POWER, p.DATA])
        self.assertEqual(types[-1], p.FINISH)
        engine.exit()
        self.assertTrue(wait_for(lambda: engine.mode == "off"))
        self.assertIsNone(self.fake.lease)
        self.assertEqual(self.fake.config["radio_type"], "sx1262")
        self.assertEqual(self.fake.tokens, {})

    def test_lossy_link_still_completes(self):
        target = SimulatedTarget(target_id=0x11, profile=2, loss=0.05, erase_s=0.0)
        engine, _ = make_engine(self.takeover, [target], {"simulate": True})
        engine.enter(None)
        self.assertTrue(wait_for(lambda: engine.mode == "ready"))
        raw, image = make_package(200 * 4)
        import openhop_gdfu.protocol as proto

        saved = proto.DATA_RESEND_MS, proto.FINISH_ACK_TIMEOUT_MS, proto.SESSION_TIMEOUT_MS
        proto.DATA_RESEND_MS, proto.FINISH_ACK_TIMEOUT_MS, proto.SESSION_TIMEOUT_MS = 60, 200, 1500
        try:
            engine.flash(0x11, parse_package("t.zip", raw))
            self.assertTrue(wait_for(lambda: engine.job["state"] in ("done", "unconfirmed", "failed"), 60))
        finally:
            proto.DATA_RESEND_MS, proto.FINISH_ACK_TIMEOUT_MS, proto.SESSION_TIMEOUT_MS = saved
        # A lost FINISH ACK is "unconfirmed": the target booted but never told us.
        self.assertIn(engine.job["state"], ("done", "unconfirmed"), engine.job.get("error"))
        self.assertEqual(target.flashed, image)
        job = engine.job
        self.assertEqual(job["frames"], -(-len(image) // 192))
        self.assertLessEqual(job["lost_frames"], job["frames"])
        self.assertIsNotNone(job["ack_rssi"])
        self.assertLessEqual(job["ack_rssi_min"], job["ack_rssi"] + 0.01)
        engine.exit()
        self.assertTrue(wait_for(lambda: engine.mode == "off"))

    def test_profile_mismatch_is_reported_and_nothing_aborted(self):
        target = SimulatedTarget(target_id=0x22, profile=1, erase_s=0.0)
        engine, radio = make_engine(self.takeover, [target], {"simulate": True})
        engine.enter(None)
        self.assertTrue(wait_for(lambda: engine.mode == "ready"))
        raw, _ = make_package(64)
        engine.flash(0x22, parse_package("t.zip", raw))
        self.assertTrue(wait_for(lambda: engine.job["state"] in ("done", "failed")))
        self.assertIn("profile mismatch", engine.job["error"])
        self.assertNotIn(p.ABORT, [f.type for f in radio.sent])
        engine.exit()

    def _finish_case(self, target):
        engine, radio = make_engine(self.takeover, [target], {"simulate": True})
        engine.enter(None)
        self.assertTrue(wait_for(lambda: engine.mode == "ready"))
        raw, image = make_package(64)
        saved = p.FINISH_ACK_TIMEOUT_MS, p.SESSION_TIMEOUT_MS
        p.FINISH_ACK_TIMEOUT_MS, p.SESSION_TIMEOUT_MS = 100, 1500
        try:
            engine.flash(target.target_id, parse_package("t.zip", raw))
            self.assertTrue(wait_for(lambda: engine.job["state"] in ("done", "unconfirmed", "failed"), 30))
        finally:
            p.FINISH_ACK_TIMEOUT_MS, p.SESSION_TIMEOUT_MS = saved
        state, error = engine.job["state"], engine.job.get("error")
        self.assertTrue(wait_for(lambda: engine.mode == "ready"))
        engine.exit()
        return state, error, image

    def test_lost_finish_ack_with_target_gone_is_unconfirmed(self):
        class LosesFinishAck(SimulatedTarget):
            def handle(self, f):
                reply = super().handle(f)
                return None if f.type == p.FINISH else reply  # applied, but the ACK is lost

        target = LosesFinishAck(target_id=0x44, profile=2, erase_s=0.0)
        state, error, image = self._finish_case(target)
        self.assertEqual(state, "unconfirmed", error)
        self.assertEqual(target.flashed, image)

    def test_finish_never_heard_and_bootloader_back_is_failed(self):
        class DeafToFinish(SimulatedTarget):
            def handle(self, f):
                return None if f.type == p.FINISH else super().handle(f)

        target = DeafToFinish(target_id=0x55, profile=2, erase_s=0.0)
        state, error, _ = self._finish_case(target)
        self.assertEqual(state, "failed")
        self.assertIn("FINISH", error)

    def test_cancel_sends_abort(self):
        target = SimulatedTarget(target_id=0x33, profile=2, erase_s=0.0)
        engine, radio = make_engine(self.takeover, [target], {"simulate": True})
        orig_send = radio.send

        def slow_send(frame, timeout_s=0.2):
            time.sleep(0.01)
            orig_send(frame, timeout_s)

        radio.send = slow_send
        engine.enter(None)
        self.assertTrue(wait_for(lambda: engine.mode == "ready"))
        raw, _ = make_package(4000 * 4)
        engine.flash(0x33, parse_package("t.zip", raw))
        self.assertTrue(wait_for(lambda: engine.job["sent"] > 0))
        engine.cancel()
        self.assertTrue(wait_for(lambda: engine.job["state"] == "cancelled"))
        self.assertEqual(radio.sent[-1].type, p.ABORT)
        self.assertEqual(target.session, 0)
        self.assertEqual(engine.mode, "ready")
        engine.exit()

    def test_idle_timeout_returns_radio(self):
        engine, _ = make_engine(self.takeover, [], {"idle_timeout_minutes": 1})
        engine.enter(JWT)
        self.assertTrue(wait_for(lambda: engine.mode == "ready"))
        engine.last_activity -= 61  # nobody has polled with the page visible for a minute
        self.assertTrue(wait_for(lambda: engine.mode == "off", 30))
        self.assertIsNone(self.fake.lease)
        self.assertEqual(self.fake.config["radio_type"], "sx1262")

    def test_recover_after_crash_restores_radio(self):
        self.takeover.acquire(JWT)  # a previous process took the radio and died
        engine, _ = make_engine(tk.Takeover(self.tmp.name, self.client), [])
        engine.recover()
        self.assertTrue(wait_for(lambda: engine.mode == "off" and engine.takeover.phase == "off"))
        self.assertIsNone(self.fake.lease)
        self.assertEqual(self.fake.config["radio_type"], "sx1262")
        self.assertEqual(self.fake.tokens, {})

    def test_entry_failure_rolls_back(self):
        def broken(hw):
            class R:
                def open(self):
                    raise RuntimeError("SPI busy")

                def close(self):
                    pass

            return R()

        engine = GdfuEngine({"default_profile": 2}, self.takeover, broken)
        engine.enter(JWT)
        self.assertTrue(wait_for(lambda: engine.mode == "off" and engine.error))
        self.assertIn("SPI busy", engine.error)
        self.assertIsNone(self.fake.lease)
        self.assertEqual(self.fake.config["radio_type"], "sx1262")
        self.assertEqual(self.takeover.phase, "off")


# Lease ownership and recovery regressions.


def test_service_sigterm_leaves_time_for_cleanup(tmp_path):
    # The manager kills the process after five seconds. A signal during the
    # runtime snapshot wait must wake it before that deadline.
    import os
    import subprocess
    import sys
    from pathlib import Path
    import openhop_gdfu

    (tmp_path / "config.json").write_text('{"simulate":true,"api_bind":"127.0.0.1","api_port":0}')
    env = dict(os.environ, OPENHOP_PLUGIN_DATA=str(tmp_path))
    env["PYTHONPATH"] = str(Path(openhop_gdfu.__file__).resolve().parents[1])
    proc = subprocess.Popen([sys.executable, "-m", "openhop_gdfu"], env=env, cwd=tmp_path)
    try:
        assert wait_for(lambda: (tmp_path / "runtime.json").exists(), 5)
        time.sleep(0.1)
        proc.terminate()
        assert proc.wait(timeout=3) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def test_managed_stop_during_blocked_open_leaves_fencing_to_host(tmp_path):
    import threading

    server = FakeRepeater()
    opened = threading.Event()
    finish = threading.Event()

    class Blocked(SimRadio):
        def open(self):
            opened.set()
            finish.wait(8)
            super().open()

    takeover = Takeover(tmp_path, RepeaterClient(server.url))
    radio = Blocked([])
    engine = GdfuEngine({}, takeover, lambda hw: radio)
    try:
        engine.enter(JWT)
        assert opened.wait(3)
        engine.shutdown()
        assert not server.tokens, "the disabled plugin cannot retry cleanup until enabled again"
        assert server.lease and not any(p.endswith("/release") for p, _ in server.lease_requests)
        finish.set()
        entry = engine._entry_thread
        assert entry and wait_for(lambda: not entry.is_alive(), 2)
        assert not radio.is_open
        other = Takeover(tmp_path, RepeaterClient(server.url))
        assert other.load() == {"method": "lease", "phase": "fencing"}
        with pytest.raises(tk.TakeoverError):
            other.acquire(JWT)
        assert not server.tokens
        server.lease = None  # Host verified process exit and reopened the device.
        assert other.acquire(JWT)["radio_type"] == "sx1262"
        assert other.release()
    finally:
        finish.set()
        server.close()


def test_stopping_during_host_restore_retires_token_without_claiming_success(tmp_path):
    server = FakeRepeater()
    engine, _ = make_engine(Takeover(tmp_path, RepeaterClient(server.url)), [])
    try:
        engine.enter(JWT)
        assert wait_for(lambda: engine.mode == "ready", 3)
        server.fail_restore = True
        engine.shutdown()
        assert not server.tokens and engine.takeover.phase == "fencing"
        assert engine.mode != "off"
    finally:
        server.close()


@pytest.mark.parametrize("block", ["acquire", "open"])
def test_shutdown_during_entry_never_publishes_ready(tmp_path, monkeypatch, block):
    import threading

    server = FakeRepeater()
    client = RepeaterClient(server.url)
    takeover = Takeover(tmp_path, client)
    radio = SimRadio([])
    modes = []
    engine = GdfuEngine({}, takeover, lambda hw: radio, lambda: modes.append(engine.mode))
    reached = threading.Event()
    resume = threading.Event()
    obj, name = (takeover, "acquire") if block == "acquire" else (radio, "open")
    real = getattr(obj, name)

    def blocked(*args):
        result = real(*args)
        reached.set()
        assert resume.wait(5)
        return result

    monkeypatch.setattr(obj, name, blocked)
    try:
        engine.enter(JWT)
        assert reached.wait(3)
        assert engine.mode == "entering" and server.lease
        stop = threading.Thread(target=engine.shutdown)
        stop.start()
        try:
            assert wait_for(lambda: not stop.is_alive() or engine.mode == "leaving", 1)
            assert server.lease, "do not acknowledge radio closure while opening"
        finally:
            resume.set()
            stop.join(4)
        assert not stop.is_alive()
        assert wait_for(lambda: engine.mode != "entering", 1)
        assert "ready" not in modes
        assert not radio.is_open and not server.lease and not server.tokens
        assert takeover.load() is None
        with pytest.raises(tk.TakeoverError):
            engine.enter(JWT)
    finally:
        resume.set()
        engine.shutdown()
        server.close()


def test_lost_revoke_reply_needs_fresh_authenticated_confirmation(tmp_path, monkeypatch):
    from openhop_gdfu.server import Api

    server = FakeRepeater()
    engine, _ = make_engine(Takeover(tmp_path, RepeaterClient(server.url)), [])
    takeover = engine.takeover
    try:
        takeover.acquire(JWT)
        request = takeover.client.request

        def lost_reply(method, path, **kwargs):
            answer = request(method, path, **kwargs)
            if method == "DELETE":
                raise OSError("lost response")
            return answer

        monkeypatch.setattr(takeover.client, "request", lost_reply)
        assert not takeover.release()
        monkeypatch.setattr(takeover.client, "request", request)
        assert not server.tokens and server.lease is None
        assert not takeover.release()  # now 401, not evidence of deletion by itself
        api = Api(engine, None, takeover.client, {}, "test")
        assert not api.authorised("wrong")
        assert takeover.phase == "revoking"
        assert api.authorised(JWT)
        assert takeover.load() is None
    finally:
        server.close()


@pytest.mark.parametrize("reply", [
    (404, {"success": False}),  # Repeater also uses 404 for a failed DB delete.
    (503, {"success": False}),
    (200, {"success": False}),
    (200, {}),
    None,  # transport failed
])
def test_cleanup_retries_only_token_deletion_after_confirmed_release(tmp_path, reply, monkeypatch):
    server = FakeRepeater(lease=True)
    try:
        client = RepeaterClient(server.url)
        takeover = Takeover(tmp_path, client)
        takeover.acquire(JWT)
        request = client.request

        def fail_delete(method, path, **kwargs):
            if method == "DELETE":
                if reply is None:
                    raise OSError("connection lost")
                return reply
            return request(method, path, **kwargs)

        monkeypatch.setattr(client, "request", fail_delete)
        assert not takeover.release()
        assert server.lease is None and server.tokens
        assert takeover.phase == "revoking"
        assert (tmp_path / "takeover.json").stat().st_mode & 0o777 == 0o600
        with pytest.raises(tk.TakeoverError):
            takeover.acquire(JWT)
        # Simulate a new process. Never re-release the radio or mint another token.
        server.calls.clear()
        assert Takeover(tmp_path, RepeaterClient(server.url)).release()
        assert server.calls == [("DELETE", "/api/auth/tokens/7")]
        assert not server.tokens and takeover.load() is None
    finally:
        server.close()


def test_storage_error_before_acquire_revokes_new_token(tmp_path, monkeypatch):
    server = FakeRepeater(lease=True)
    try:
        takeover = Takeover(tmp_path, RepeaterClient(server.url))

        def disk_full(state):
            raise OSError("disk full")

        monkeypatch.setattr(takeover, "_save", disk_full)
        with pytest.raises(OSError, match="disk full"):
            takeover.acquire(JWT)
        assert not server.tokens and server.lease is None
        assert not server.lease_requests
    finally:
        server.close()


def test_lease_discovery_and_release_need_neither_config_export_nor_restart():
    with tempfile.TemporaryDirectory() as root:
        server = FakeRepeater(lease=True)
        try:
            takeover = Takeover(root, RepeaterClient(server.url))
            assert takeover.acquire(JWT)["radio_type"] == "sx1262"
            assert ("GET", "/api/config_export") not in server.calls
            assert takeover.release("test")
            assert server.lease is None and not server.tokens
            assert server.lease_requests[-1][1]["radio_closed"] is True
            assert not any(path in ('/api/config_import', '/api/restart_service') for _, path in server.calls)
        finally:
            server.close()


def test_unconfirmed_restore_keeps_recovery_state_and_does_not_report_off():
    with tempfile.TemporaryDirectory() as root:
        server = FakeRepeater(lease=True)
        try:
            takeover = Takeover(root, RepeaterClient(server.url))
            takeover.acquire(JWT)
            radio = SimRadio([])
            engine = GdfuEngine({}, takeover, lambda hardware: radio)
            radio.open()
            engine.radio = radio
            engine.mode = 'ready'
            server.fail_restore = True
            engine._leave('test')
            assert engine.mode == 'leaving'
            assert takeover.load() and server.tokens
            server.fail_restore = False
            engine._leave('retry')
            assert engine.mode == 'off' and takeover.load() is None
        finally:
            server.close()


def test_renewal_failure_closes_the_radio_before_returning_the_lease():
    with tempfile.TemporaryDirectory() as root:
        server = FakeRepeater(lease=True)
        try:
            takeover = Takeover(root, RepeaterClient(server.url))
            radio = SimRadio([])
            engine = GdfuEngine({}, takeover, lambda hardware: radio)
            engine.enter(JWT)
            assert wait_for(lambda: engine.mode == 'ready')
            server.fail_renew = True
            engine._renew_lease()
            assert engine.radio is None and engine._cancel_job.is_set()
            assert engine.mode == 'off'
            assert server.lease_requests[-1][1]['radio_closed'] is True
        finally:
            server.close()


def test_resumed_entry_recovers_owned_lease_without_acquiring_again():
    with tempfile.TemporaryDirectory() as root:
        server = FakeRepeater(lease=True)
        try:
            takeover = Takeover(root, RepeaterClient(server.url))
            takeover.acquire(JWT)
            state = takeover.load()
            state.pop('lease_id')  # HTTP response was lost before it could be saved.
            takeover._save(state)
            takeover.resume_entry(state)
            assert takeover.load()['lease_id'] == 'lease-1'
            assert sum(path.endswith('/acquire') for path, _ in server.lease_requests) == 1
        finally:
            server.close()


def test_resumed_entry_never_opens_an_expired_lease():
    from openhop_gdfu.takeover import TakeoverError
    with tempfile.TemporaryDirectory() as root:
        server = FakeRepeater(lease=True)
        try:
            takeover = Takeover(root, RepeaterClient(server.url))
            takeover.acquire(JWT)
            server.fail_renew = True
            with pytest.raises(TakeoverError):
                takeover.resume_entry(takeover.load())
        finally:
            server.close()


if __name__ == "__main__":
    unittest.main()
