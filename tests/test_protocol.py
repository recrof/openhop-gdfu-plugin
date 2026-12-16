import json
import os
import unittest

from helpers import make_package  # noqa: F401  (sets sys.path)
from openhop_gdfu import protocol as p


class ProtocolTests(unittest.TestCase):
    def test_hand_checked_wire_bytes(self):
        f = p.Frame(p.DATA, profile=1, target_id=0x01020304, session_id=0x0102030405060708,
                    sequence=0x0A0B0C0D, offset=0x10111213, payload=b"\xAA\xBB")
        self.assertEqual(
            f.encode().hex().upper(),
            "47444655010401000102030401020304050607080A0B0C0D101112130002AABB67F3218B",
        )

    def test_upstream_vectors(self):
        with open(os.path.join(os.path.dirname(__file__), "gdfu-test-vectors.json")) as fh:
            vectors = json.load(fh)["frames"]
        for v in vectors:
            with self.subTest(v["name"]):
                raw = bytes.fromhex(v["hex"])
                if v["valid"]:
                    self.assertEqual(p.decode(raw).encode(), raw)
                else:
                    with self.assertRaisesRegex(p.FrameError, v["error"]):
                        p.decode(raw)

    def test_decoder_rejections(self):
        good = p.Frame(p.ACK, profile=2, target_id=1, payload=b"x").encode()
        with self.assertRaises(p.FrameError):
            p.decode(good[:-1])
        with self.assertRaises(p.FrameError):
            p.decode(good + b"\x00")
        bad_flags = bytearray(good)
        bad_flags[7] = 1
        with self.assertRaises(p.FrameError):
            p.decode(bytes(bad_flags))

    def test_chunks_and_timeouts(self):
        self.assertEqual(p.data_chunk_len(1000), 192)
        self.assertEqual(p.data_chunk_len(5), 8)
        self.assertEqual(p.data_chunk_len(0), 0)
        self.assertEqual(p.start_ack_timeout_ms(4096), 15000)
        self.assertGreater(p.start_ack_timeout_ms(0xC4000), 15000)
        self.assertEqual(p.start_payload(4, 0, 0, 0x1234), bytes([4, 0, 0, 0]) + bytes(8) + b"\x34\x12\x00\x00")
        self.assertEqual(p.DATA_TRIES, 23)

    def test_data_resend_schedule_backs_off_and_keeps_patience(self):
        waits = p.data_resend_schedule_ms()
        self.assertEqual(waits[:5], [30, 60, 120, 240, 450])
        self.assertTrue(all(w == p.DATA_RESEND_MS for w in waits[4:]))
        self.assertGreaterEqual(sum(waits), p.DATA_ACK_TIMEOUT_MS * p.MAX_RETRIES)
        self.assertLess(sum(waits) - waits[-1], p.DATA_ACK_TIMEOUT_MS * p.MAX_RETRIES)

    def test_target_id_parsing(self):
        self.assertEqual(p.parse_target_id("gdfu:1A2B3C4D"), 0x1A2B3C4D)
        self.assertEqual(p.parse_target_id("0x00000001"), 1)
        for bad in ("0", "", "123456789", "zz"):
            with self.assertRaises(ValueError):
                p.parse_target_id(bad)


if __name__ == "__main__":
    unittest.main()
