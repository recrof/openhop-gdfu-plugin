import tempfile
import threading
from types import SimpleNamespace

import pytest

from openhop_gdfu.takeover import RepeaterClient, Takeover
from openhop_gdfu.engine import GdfuEngine
from openhop_gdfu.sim import SimRadio
from fake_repeater import FakeRepeater, JWT
from test_takeover_engine import wait_for


def test_native_close_does_not_acknowledge_failed_hardware_cleanup():
    from openhop_gdfu.radio import Sx1262Gfsk
    def fail():
        raise OSError('synthetic close failure')
    radio = Sx1262Gfsk.__new__(Sx1262Gfsk)
    radio._lock = threading.RLock()
    radio._radio = SimpleNamespace(cleanup=fail, lora=SimpleNamespace(setSleep=lambda _: None))
    radio._lora = radio._radio.lora
    radio._front_end = lambda *args, **kwargs: None
    with pytest.raises(OSError):
        radio.close()
    assert radio.is_open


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


@pytest.mark.parametrize('raises', [False, True])
@pytest.mark.parametrize('cleanup_fails', [False, True])
def test_failed_native_begin_retains_handle_until_cleanup(monkeypatch, raises, cleanup_fails):
    from openhop_gdfu.radio import Sx1262Gfsk, RadioError
    closed = []
    def begin():
        if raises:
            raise OSError('synthetic begin error')
        return False
    def cleanup():
        if cleanup_fails:
            raise OSError('synthetic cleanup error')
        closed.append(True)
    partial = SimpleNamespace(begin=begin, cleanup=cleanup, lora=SimpleNamespace(setSleep=lambda _: None))
    radio = Sx1262Gfsk({'radio_type': 'sx1262'})
    monkeypatch.setattr(radio, '_build_radio', lambda: partial)
    with pytest.raises((RadioError, OSError)):
        radio.open()
    assert radio.is_open
    if cleanup_fails:
        with pytest.raises(OSError):
            radio.close()
        assert radio.is_open
    else:
        radio.close()
        assert closed and not radio.is_open


def test_native_close_waits_for_gpio_worker_before_acknowledging(monkeypatch):
    from openhop_gdfu.radio import Sx1262Gfsk
    order = []
    stop = threading.Event()
    class Worker:
        def join(self, timeout):
            assert stop.is_set()
            order.append('worker stopped')
        def is_alive(self):return False
    partial = SimpleNamespace(_gpio_manager=SimpleNamespace(_edge_stop_events={22:stop},_edge_threads={22:Worker()}),
                              cleanup=lambda:order.append('pins closed'))
    radio = Sx1262Gfsk({'radio_type':'sx1262'})
    radio._radio = partial
    monkeypatch.setattr(radio, '_front_end', lambda *args, **kwargs:None)
    radio.close()
    assert order == ['worker stopped','pins closed'] and not radio.is_open


def test_native_begin_system_exit_becomes_a_recoverable_error(monkeypatch):
    from openhop_gdfu.radio import Sx1262Gfsk, RadioError
    def fail():raise SystemExit(1)
    partial = SimpleNamespace(begin=fail,lora=object())
    radio = Sx1262Gfsk({'radio_type':'sx1262'})
    monkeypatch.setattr(radio, '_build_radio',lambda:partial)
    with pytest.raises(RadioError):radio.open()
    assert radio.is_open


def test_native_open_uses_the_chip_handle_created_by_begin(monkeypatch):
    from openhop_gdfu.radio import Sx1262Gfsk
    partial = SimpleNamespace(lora=None)
    def begin():
        partial.lora = SimpleNamespace(busyCheck=lambda timeout:False)
        return True
    partial.begin=begin
    radio=Sx1262Gfsk({'radio_type':'sx1262'})
    monkeypatch.setattr(radio,'_build_radio',lambda:partial)
    radio.open()
    radio._busy_wait()
    assert radio._lora is partial.lora
