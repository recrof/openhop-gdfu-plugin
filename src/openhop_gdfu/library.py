"""Firmware packages kept in the plugin's data directory for reuse."""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time

from .firmware import FirmwareError, FirmwarePackage, parse_package

MAX_PACKAGES = 32


def _safe_name(name: str) -> str:
    name = os.path.basename(str(name or "firmware.zip")).strip() or "firmware.zip"
    name = re.sub(r"[^A-Za-z0-9._+-]", "_", name)[:120]
    return name if name.lower().endswith(".zip") else name + ".zip"


class FirmwareLibrary:
    def __init__(self, data_dir: str):
        self.dir = os.path.join(data_dir, "firmware")
        os.makedirs(self.dir, exist_ok=True)
        self.index_path = os.path.join(self.dir, "index.json")
        self._lock = threading.Lock()

    def _load(self) -> dict:
        try:
            with open(self.index_path, encoding="utf-8") as fh:
                data = json.load(fh)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save(self, index: dict) -> None:
        tmp = self.index_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(index, fh, indent=1)
        os.replace(tmp, self.index_path)

    def list(self) -> list:
        with self._lock:
            items = list(self._load().values())
        return sorted(items, key=lambda e: e.get("uploaded_at", 0), reverse=True)

    def add(self, name: str, raw: bytes) -> dict:
        pkg = parse_package(_safe_name(name), raw)  # raises FirmwareError
        fid = hashlib.sha256(raw).hexdigest()[:16]
        with self._lock:
            index = self._load()
            if fid not in index and len(index) >= MAX_PACKAGES:
                raise FirmwareError(f"the library holds {MAX_PACKAGES} packages; delete one first")
            path = os.path.join(self.dir, f"{fid}.zip")
            with open(path + ".tmp", "wb") as fh:
                fh.write(raw)
            os.replace(path + ".tmp", path)
            entry = {
                "id": fid,
                "name": pkg.name,
                "size": len(raw),
                "uploaded_at": index.get(fid, {}).get("uploaded_at") or time.time(),
                **pkg.summary(),
            }
            entry["name"] = pkg.name
            index[fid] = entry
            self._save(index)
            return entry

    def get(self, fid: str) -> FirmwarePackage:
        if not re.fullmatch(r"[0-9a-f]{16}", str(fid or "")):
            raise FirmwareError("unknown firmware id")
        with self._lock:
            entry = self._load().get(fid)
        if not entry:
            raise FirmwareError("unknown firmware id")
        with open(os.path.join(self.dir, f"{fid}.zip"), "rb") as fh:
            return parse_package(entry["name"], fh.read())

    def delete(self, fid: str) -> bool:
        with self._lock:
            index = self._load()
            if fid not in index:
                return False
            index.pop(fid)
            self._save(index)
            try:
                os.remove(os.path.join(self.dir, f"{fid}.zip"))
            except FileNotFoundError:
                pass
            return True
