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

tk.RESTART_SETTLE_S = 0.1
tk.POLL_S = 0.05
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
        self.takeover = tk.Takeover(self.tmp.name, self.client, "auto")

    def tearDown(self):
        self.fake.close()
        self.tmp.cleanup()


class TakeoverTests(Base):
    def test_acquire_and_release_restore_radio_type_and_revoke_token(self):
        hw = self.takeover.acquire(JWT)
        self.assertEqual(hw["radio_type"], "sx1262")
        self.assertEqual(self.fake.running_radio_type, "none")
        self.assertEqual(self.takeover.phase, "active")
        self.assertEqual(len(self.fake.tokens), 1)
        self.assertTrue(self.takeover.release("test"))
        self.assertEqual(self.fake.running_radio_type, "sx1262")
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
    def test_full_flash_through_restart_takeover(self):
        target = SimulatedTarget(target_id=0xA1B2C3D4, board_id=4, profile=2, erase_s=0.05)
        engine, radio = make_engine(self.takeover, [target])
        engine.enter(JWT)
        self.assertTrue(wait_for(lambda: engine.mode == "ready"), engine.error)
        self.assertEqual(self.fake.running_radio_type, "none")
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
        self.assertEqual(self.fake.running_radio_type, "sx1262")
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
        self.assertEqual(self.fake.running_radio_type, "sx1262")

    def test_recover_after_crash_restores_radio(self):
        self.takeover.acquire(JWT)  # a previous process took the radio and died
        engine, _ = make_engine(tk.Takeover(self.tmp.name, self.client), [])
        engine.recover()
        self.assertTrue(wait_for(lambda: engine.mode == "off" and engine.takeover.phase == "off"))
        self.assertEqual(self.fake.running_radio_type, "sx1262")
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
        self.assertEqual(self.fake.running_radio_type, "sx1262")
        self.assertEqual(self.takeover.phase, "off")


# Lease ownership and recovery regressions.


def test_lease_discovery_and_release_need_neither_config_export_nor_restart():
    with tempfile.TemporaryDirectory() as root:
        server = FakeRepeater(lease=True)
        try:
            takeover = Takeover(root, RepeaterClient(server.url), "auto")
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
            takeover = Takeover(root, RepeaterClient(server.url), "auto")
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
            takeover = Takeover(root, RepeaterClient(server.url), 'auto')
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
            takeover = Takeover(root, RepeaterClient(server.url), 'auto')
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
            takeover = Takeover(root, RepeaterClient(server.url), 'auto')
            takeover.acquire(JWT)
            server.fail_renew = True
            with pytest.raises(TakeoverError):
                takeover.resume_entry(takeover.load())
        finally:
            server.close()


if __name__ == "__main__":
    unittest.main()
