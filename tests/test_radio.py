import threading
import unittest
from types import SimpleNamespace

import pytest

from helpers import make_package  # noqa: F401
from openhop_gdfu import radio as r


class FakeLora:
    """Records SX126x commands; answers reads like a chip that received one frame."""

    def __init__(self, rx_frame=b""):
        self.writes = []
        self.rx_frame = rx_frame
        self.irq = 0
        self.rx_pending = False
        self.garbled = 0  # this many frames arrive with a bad CRC before the good one
        self.regs = {r.REG_TX_MODULATION: 0x10}

    def busyCheck(self, timeout=100):
        return False

    def _writeBytes(self, op, data, n):
        self.writes.append((op, tuple(data[:n])))
        if op == r.OP_SET_TX:
            self.irq = r.IRQ_TX_DONE
        if op == r.OP_SET_RX and self.rx_frame:
            self.rx_pending = True  # "arrives" on the next status read, like real air time
        if op == r.OP_CLEAR_IRQ_STATUS:
            self.irq = 0
        if op == r.OP_WRITE_REGISTER:
            self.regs[(data[0] << 8) | data[1]] = data[2]

    def _readBytes(self, op, n, address=(), n_address=0):
        if op == r.OP_GET_IRQ_STATUS:
            if self.rx_pending and not self.irq & r.IRQ_TX_DONE:
                self.irq |= r.IRQ_RX_DONE
                if self.garbled:
                    self.garbled -= 1
                    self.irq |= r.IRQ_CRC_ERR  # continuous RX: the next one follows
                else:
                    self.rx_pending = False
            return (0, self.irq >> 8, self.irq & 0xFF)
        if op == r.OP_READ_REGISTER:
            return (0, self.regs.get((address[0] << 8) | address[1], 0))
        if op == r.OP_GET_RX_BUFFER_STATUS:
            return (0, len(self.rx_frame), 0x00)
        if op == r.OP_GET_PACKET_STATUS:
            return (0, 0, 150, 150)
        if op == r.OP_READ_BUFFER:
            return (0,) + tuple(self.rx_frame[: n - 1])
        return (0,) * n

    def setSleep(self, x):
        pass


class FakeRadio:
    def __init__(self, lora):
        self.lora = lora
        self.pins = []

    def _control_tx_rx_pins(self, tx_mode):
        self.pins.append(tx_mode)

    def cleanup(self):
        pass


def make(rx_frame=b""):
    g = r.Sx1262Gfsk({"radio_type": "sx1262", "sx1262": {}})
    lora = FakeLora(rx_frame)
    g._radio, g._lora = FakeRadio(lora), lora
    return g, lora


class RadioTests(unittest.TestCase):
    def test_link_parameters_match_gdfu_contract(self):
        # 80 kbit/s -> BR 0x003200; 28 kHz -> Fdev 0x0072B0; BT 0.5; 187.2 kHz.
        self.assertEqual(r.modulation_params(), (0x00, 0x32, 0x00, 0x09, 0x12, 0x00, 0x72, 0xB0))
        self.assertEqual(r.packet_params(34), (0x00, 0x20, 0x05, 0x10, 0x00, 0x01, 34, 0x02, 0x01))
        self.assertEqual(r.frf(433_175_000), (433_175_000 << 25) // 32_000_000)
        self.assertEqual(r.frf(433_175_000), 454_216_908)
        self.assertEqual(r.calibrate_image_args(864_100_000), (0xD7, 0xDB))
        self.assertEqual(r.calibrate_image_args(433_175_000), (0x6B, 0x6F))

    def test_configure_sequence(self):
        g, lora = make()
        g.configure(864_100_000, 14)
        ops = [w[0] for w in lora.writes]
        self.assertIn((r.OP_SET_PACKET_TYPE, (0x00,)), lora.writes)
        self.assertIn((r.OP_SET_PA_CONFIG, (0x04, 0x07, 0x00, 0x01)), lora.writes)
        self.assertIn((r.OP_SET_TX_PARAMS, (14, 0x04)), lora.writes)
        self.assertIn((r.OP_WRITE_REGISTER, (0x06, 0xC0, 0x13, 0x37)), lora.writes)
        self.assertEqual(lora.regs[r.REG_TX_MODULATION], 0x14)  # errata bit set, others kept
        self.assertEqual(lora.regs[r.REG_RX_GAIN], 0x96)
        self.assertLess(ops.index(r.OP_SET_PACKET_TYPE), ops.index(r.OP_SET_RF_FREQUENCY))

    def test_tx_power_clamped(self):
        g, lora = make()
        g.max_tx_dbm = 19
        g.set_tx_power(22)
        self.assertEqual(lora.writes[-1], (r.OP_SET_TX_PARAMS, (19, 0x04)))

    def test_send_and_receive(self):
        frame = bytes(range(40))
        g, lora = make(rx_frame=frame)
        g.send(frame)
        self.assertIn((r.OP_WRITE_BUFFER, (0x00,) + tuple(frame)), lora.writes)
        self.assertIn((r.OP_SET_PACKET_PARAMS, r.packet_params(40)), lora.writes)
        self.assertEqual(g._radio.pins[:2], [True, False])  # TXEN for the burst, then back
        # RX is armed by send() itself, straight after TX_DONE, with no standby between.
        ops = [op for op, _ in lora.writes]
        after_tx = ops[ops.index(r.OP_SET_TX) + 1 :]
        self.assertEqual(after_tx[:2], [r.OP_SET_PACKET_PARAMS, r.OP_SET_RX])
        self.assertNotIn(r.OP_SET_STANDBY, after_tx)
        self.assertIsNotNone(g.turnaround_ms)
        n = len(lora.writes)
        got = g.recv(0.5, want_rssi=True)
        self.assertEqual(got, (frame, -75.0))
        # recv() must not re-arm (that would drop a frame already arriving)
        self.assertNotIn(r.OP_SET_RX, [op for op, _ in lora.writes[n:]])

    def test_garbled_frames_are_counted_and_skipped(self):
        frame = bytes(range(20))
        g, lora = make(rx_frame=frame)
        lora.garbled = 2
        g.send(frame)
        self.assertEqual(g.recv(0.5), (frame, None))
        self.assertEqual(g.crc_errors, 2)

    def test_standby_keeps_oscillator_running(self):
        g, lora = make()
        g.configure(864_100_000, 14)
        standbys = [d for op, d in lora.writes if op == r.OP_SET_STANDBY]
        self.assertEqual(standbys[0], (r.STDBY_RC,))  # calibration
        self.assertTrue(all(d == (r.STDBY_XOSC,) for d in standbys[1:]))
        self.assertIn((r.OP_SET_RX_TX_FALLBACK_MODE, (r.FALLBACK_STDBY_XOSC,)), lora.writes)
        n = len(lora.writes)
        g.send(bytes(40))
        g.recv(0.05)
        self.assertNotIn((r.OP_SET_STANDBY, (r.STDBY_RC,)), lora.writes[n:])

    def test_hardware_summary(self):
        self.assertTrue(r.hardware_summary({"radio_type": "sx1262", "sx1262": {}})["supported"])
        self.assertFalse(r.hardware_summary({"radio_type": "kiss"})["supported"])
        two = {"radio_type": "sx1262", "sx1262": {}, "radios": [{}, {}]}
        self.assertIn("multi-radio", r.hardware_summary(two)["reason"])


class ConfigNumberTests(unittest.TestCase):
    def test_int_accepts_float_text_and_hex(self):
        self.assertEqual(r._int("869618000.0"), 869_618_000)
        self.assertEqual(r._int(869618000.0), 869_618_000)
        self.assertEqual(r._int("0x12"), 0x12)
        self.assertEqual(r._int(" 18 "), 18)
        self.assertEqual(r._int(None, 7), 7)
        self.assertEqual(r._int("", -1), -1)

    def test_summary_with_float_frequency(self):
        hw = {"radio_type": "sx1262", "radio": {"frequency": "869618000.0", "bandwidth": "62500.0"}, "sx1262": {}}
        s = r.hardware_summary(hw)
        self.assertEqual(s["mesh_frequency_hz"], 869_618_000)
        self.assertTrue(s["supported"], s)


# Native radio initialization and cleanup regressions.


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


if __name__ == "__main__":
    unittest.main()
