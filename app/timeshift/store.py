"""Dateispeicher unter /timeshift: atomar schreiben, Größen mitzählen."""
import asyncio
import os
import shutil
from pathlib import Path


class Store:
    def __init__(self, base: Path):
        self.base = Path(base)
        self._sizes: dict[str, int] = {}

    def wipe(self) -> None:
        """Beim Start: Reste einer vorigen Laufzeit entfernen."""
        self.base.mkdir(parents=True, exist_ok=True)
        for child in self.base.iterdir():
            if child.is_dir():
                shutil.rmtree(child, ignore_errors=True)
            else:
                child.unlink(missing_ok=True)
        self._sizes.clear()

    def path(self, sid: str, track: str, name: str) -> Path:
        return self.base / sid / track / name

    def prepare(self, sid: str) -> None:
        (self.base / sid).mkdir(parents=True, exist_ok=True)
        self._sizes.setdefault(sid, 0)

    def _write_sync(self, p: Path, data: bytes) -> int:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(p.name + ".tmp")
        tmp.write_bytes(data)
        os.replace(tmp, p)
        return len(data)

    async def write(self, sid: str, track: str, name: str, data: bytes) -> int:
        n = await asyncio.to_thread(self._write_sync, self.path(sid, track, name), data)
        self._sizes[sid] = self._sizes.get(sid, 0) + n
        return n

    def remove(self, sid: str, track: str, name: str) -> None:
        p = self.path(sid, track, name)
        try:
            size = p.stat().st_size
            p.unlink()
            self._sizes[sid] = max(0, self._sizes.get(sid, 0) - size)
        except FileNotFoundError:
            pass

    def remove_session(self, sid: str) -> None:
        shutil.rmtree(self.base / sid, ignore_errors=True)
        self._sizes.pop(sid, None)

    def session_bytes(self, sid: str) -> int:
        return self._sizes.get(sid, 0)

    def total_bytes(self) -> int:
        return sum(self._sizes.values())

    def free_bytes(self) -> int:
        return shutil.disk_usage(self.base).free
