import tempfile
import unittest

from helpers import make_package
from openhop_gdfu import protocol as p
from openhop_gdfu.firmware import FirmwareError, crc16_nordic, parse_package
from openhop_gdfu.library import FirmwareLibrary


class FirmwareTests(unittest.TestCase):
    def test_crc16_check_value(self):
        # CRC-16/CCITT-FALSE check value
        self.assertEqual(crc16_nordic(b"123456789"), 0x29B1)

    def test_application_package(self):
        raw, image = make_package(1000 * 4)
        pkg = parse_package("x.zip", raw)
        self.assertEqual(pkg.kind, "application")
        self.assertEqual(pkg.mode, p.MODE_APPLICATION)
        self.assertEqual(pkg.app_size, len(image))
        self.assertEqual(len(pkg.dat), 14)

    def test_softdevice_bootloader_sizes(self):
        raw, _ = make_package(8192, kind="softdevice_bootloader")
        pkg = parse_package("sdbl.zip", raw)
        self.assertEqual(pkg.mode, p.MODE_SOFTDEVICE | p.MODE_BOOTLOADER)
        self.assertEqual((pkg.sd_size, pkg.bl_size), (8192 - 1024, 1024))

    def test_rejections(self):
        cases = {
            "crc": make_package(4096, crc=0x1234)[0],
            "device type": make_package(4096, device_type=0x41)[0],
            "multiple of 4": make_package(4095)[0],
            "too long": make_package(4096, dat_extra=bytes(200))[0],
            "not a .zip": b"hello",
        }
        for why, raw in cases.items():
            with self.subTest(why), self.assertRaises(FirmwareError):
                parse_package("x.zip", raw)

    def test_library_round_trip(self):
        with tempfile.TemporaryDirectory() as d:
            lib = FirmwareLibrary(d)
            raw, image = make_package(2048)
            entry = lib.add("../../evil name.zip", raw)
            self.assertEqual(entry["name"], "evil_name.zip")
            self.assertEqual(lib.get(entry["id"]).image, image)
            self.assertEqual([e["id"] for e in lib.list()], [entry["id"]])
            self.assertTrue(lib.delete(entry["id"]))
            with self.assertRaises(FirmwareError):
                lib.get(entry["id"])
            with self.assertRaises(FirmwareError):
                lib.get("../../etc/passwd")


if __name__ == "__main__":
    unittest.main()
