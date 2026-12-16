"""Nordic legacy DFU packages (the nrfutil .zip MeshCore ships) for GDFU.

GDFU carries the same package BLE Legacy DFU uses: manifest.json naming an
init packet (.dat) and an image (.bin). Everything a target would refuse after
START (which already erased its application) is refused here first.
"""

from __future__ import annotations

import io
import json
import struct
import zipfile
from dataclasses import asdict, dataclass

from . import protocol

MAX_PACKAGE_BYTES = 4 * 1024 * 1024
# Largest application slot on the GDFU bootloader (0xC4000).
MAX_IMAGE_BYTES = 0xC4000
DEVICE_TYPE_NRF52 = 0x52
SECTIONS = ("application", "softdevice_bootloader", "softdevice", "bootloader")


class FirmwareError(ValueError):
    pass


def crc16_nordic(data: bytes) -> int:
    """CRC-16/CCITT-FALSE as Nordic's DFU computes it."""
    crc = 0xFFFF
    for byte in data:
        crc = ((crc >> 8) & 0xFF) | ((crc << 8) & 0xFFFF)
        crc ^= byte
        crc ^= (crc & 0xFF) >> 4
        crc ^= (crc << 12) & 0xFFFF
        crc ^= ((crc & 0xFF) << 5) & 0xFFFF
    return crc & 0xFFFF


@dataclass
class InitPacket:
    device_type: int
    device_revision: int
    application_version: int
    softdevice_req: list
    image_crc16: int | None


def parse_init_packet(dat: bytes) -> InitPacket:
    """Legacy init packet: type, revision, app version, SD list, then CRC16."""
    if len(dat) < 10:
        raise FirmwareError(f"init packet is {len(dat)} bytes; too short to be one")
    dev_type, dev_rev, app_ver, n_sd = struct.unpack_from("<HHIH", dat, 0)
    pos = 10
    if pos + 2 * n_sd > len(dat):
        raise FirmwareError("init packet lists more SoftDevice IDs than it holds")
    sd_req = list(struct.unpack_from(f"<{n_sd}H", dat, pos)) if n_sd else []
    pos += 2 * n_sd
    crc = struct.unpack_from("<H", dat, pos)[0] if pos + 2 <= len(dat) else None
    return InitPacket(dev_type, dev_rev, app_ver, sd_req, crc)


@dataclass
class FirmwarePackage:
    name: str
    kind: str  # application | softdevice_bootloader | softdevice | bootloader
    mode: int
    dat: bytes
    image: bytes
    sd_size: int
    bl_size: int
    app_size: int
    init: InitPacket
    crc16: int
    warnings: list

    def summary(self) -> dict:
        return {
            "name": self.name,
            "kind": self.kind,
            "mode": self.mode,
            "image_bytes": len(self.image),
            "init_bytes": len(self.dat),
            "sd_size": self.sd_size,
            "bl_size": self.bl_size,
            "app_size": self.app_size,
            "crc16": f"0x{self.crc16:04X}",
            "init": asdict(self.init),
            "warnings": list(self.warnings),
        }


def _int(value, what: str) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise FirmwareError(f"manifest {what} is not a number") from None
    if number < 0:
        raise FirmwareError(f"manifest {what} is negative")
    return number


def parse_package(name: str, raw: bytes) -> FirmwarePackage:
    if len(raw) > MAX_PACKAGE_BYTES:
        raise FirmwareError(f"package is {len(raw)} bytes; the limit is {MAX_PACKAGE_BYTES}")
    try:
        zf = zipfile.ZipFile(io.BytesIO(raw))
    except zipfile.BadZipFile:
        raise FirmwareError("not a .zip file; GDFU takes the Nordic DFU package (.zip)") from None
    with zf:
        names = set(zf.namelist())
        if "manifest.json" not in names:
            raise FirmwareError("no manifest.json: this is not a Nordic DFU package")
        for info in zf.infolist():
            if info.file_size > MAX_PACKAGE_BYTES:
                raise FirmwareError(f"{info.filename} is too large")
        try:
            manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise FirmwareError("manifest.json is not valid JSON") from None
        sections = (manifest or {}).get("manifest") or {}
        present = [key for key in SECTIONS if isinstance(sections.get(key), dict)]
        if not present:
            raise FirmwareError("manifest names no application, SoftDevice or bootloader")
        if len(present) > 1:
            raise FirmwareError(
                "package holds " + " and ".join(present) + "; GDFU sends one image per session"
            )
        kind = present[0]
        section = sections[kind]
        dat_name, bin_name = section.get("dat_file"), section.get("bin_file")
        if not isinstance(dat_name, str) or not isinstance(bin_name, str):
            raise FirmwareError(f"manifest {kind} lacks dat_file/bin_file")
        if dat_name not in names or bin_name not in names:
            raise FirmwareError("manifest names a file the package does not contain")
        dat = zf.read(dat_name)
        image = zf.read(bin_name)

    warnings: list[str] = []
    if not dat or len(dat) > protocol.MAX_PAYLOAD:
        raise FirmwareError(
            f"init packet is {len(dat)} bytes; GDFU carries it in one frame of at most {protocol.MAX_PAYLOAD}"
        )
    if not image:
        raise FirmwareError("image is empty")
    if len(image) % 4:
        raise FirmwareError(f"image is {len(image)} bytes; GDFU needs a multiple of 4")
    if len(image) > MAX_IMAGE_BYTES:
        raise FirmwareError(f"image is {len(image)} bytes; the target's slot holds {MAX_IMAGE_BYTES}")

    init = parse_init_packet(dat)
    if init.device_type != DEVICE_TYPE_NRF52:
        raise FirmwareError(
            f"init packet device type is 0x{init.device_type:04X}; GDFU targets take 0x0052 (nRF52)"
        )
    crc = crc16_nordic(image)
    if init.image_crc16 is None:
        raise FirmwareError("init packet carries no image CRC16; the target checks it at FINISH")
    if init.image_crc16 != crc:
        raise FirmwareError(
            f"image CRC16 is 0x{crc:04X} but the init packet says 0x{init.image_crc16:04X}"
        )
    packet = section.get("init_packet_data")
    if isinstance(packet, dict) and packet.get("firmware_crc16") not in (None, crc):
        raise FirmwareError("manifest firmware_crc16 does not match the image")

    sd = bl = app = 0
    if kind == "application":
        mode, app = protocol.MODE_APPLICATION, len(image)
        if init.device_revision not in (0xFFFF,):
            warnings.append(f"device revision 0x{init.device_revision:04X} (GDFU packages use 0xFFFF)")
    elif kind == "softdevice_bootloader":
        mode = protocol.MODE_SOFTDEVICE | protocol.MODE_BOOTLOADER
        sd = _int(section.get("sd_size", 0), "sd_size")
        bl = _int(section.get("bl_size", 0), "bl_size")
        if sd + bl != len(image):
            raise FirmwareError("sd_size + bl_size does not match the image size")
    elif kind == "softdevice":
        mode, sd = protocol.MODE_SOFTDEVICE, len(image)
    else:
        mode, bl = protocol.MODE_BOOTLOADER, len(image)
    if kind != "application":
        warnings.append(
            "SoftDevice/bootloader package: the target refuses a bootloader that is not a GDFU build "
            "for its board and band, and older GDFU bootloaders refuse these modes outright"
        )
    return FirmwarePackage(
        name=name,
        kind=kind,
        mode=mode,
        dat=dat,
        image=image,
        sd_size=sd,
        bl_size=bl,
        app_size=app,
        init=init,
        crc16=crc,
        warnings=warnings,
    )
