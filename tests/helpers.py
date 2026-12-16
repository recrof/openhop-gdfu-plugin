import io
import json
import os
import struct
import sys
import zipfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from openhop_gdfu.firmware import crc16_nordic  # noqa: E402


def make_package(image_size=4096, kind="application", crc=None, device_type=0x52, dat_extra=b"", seed=7):
    image = bytes((i * seed + 3) & 0xFF for i in range(image_size))
    c = crc16_nordic(image) if crc is None else crc
    dat = struct.pack("<HHIHHH", device_type, 0xFFFF, 0xFFFFFFFF, 1, 0xFFFE, c) + dat_extra
    section = {"bin_file": "app.bin", "dat_file": "app.dat", "init_packet_data": {"device_type": device_type}}
    if kind == "softdevice_bootloader":
        section.update(sd_size=image_size - 1024, bl_size=1024)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("manifest.json", json.dumps({"manifest": {kind: section}}))
        zf.writestr("app.dat", dat)
        zf.writestr("app.bin", image)
    return buf.getvalue(), image
