"""Registry aller Sessions: Limits, Wiederverwendung, Grace, Janitor."""
import asyncio
import logging
import time
import uuid

from ..backend_client import BackendClient
from ..config import Settings
from ..errors import ApiError
from ..metrics import METRICS
from .dash import DashMirror
from .fetch import Fetcher
from .hls import HlsMirror
from .session import Session
from .store import Store

log = logging.getLogger("ur.manager")


class SessionManager:
    def __init__(self, settings: Settings, store: Store, fetcher: Fetcher,
                 backend: BackendClient, clock=time.time):
        self.settings = settings
        self.store = store
        self.fetcher = fetcher
        self.backend = backend
        self.clock = clock
        self.sessions: dict[str, Session] = {}
        self._by_key: dict[tuple, str] = {}
        self._create_lock = asyncio.Lock()
        self._janitor: asyncio.Task | None = None

    # ---- Lebenszyklus ---------------------------------------------------
    def start_janitor(self) -> None:
        self._janitor = asyncio.create_task(self._janitor_loop(), name="janitor")

    async def shutdown(self) -> None:
        if self._janitor:
            self._janitor.cancel()
            await asyncio.gather(self._janitor, return_exceptions=True)
        for sid in list(self.sessions):
            await self.close(sid)

    async def _janitor_loop(self) -> None:
        while True:
            await asyncio.sleep(self.settings.janitor_interval_s)
            try:
                await self.sweep()
            except Exception:
                log.exception("janitor")

    async def sweep(self) -> None:
        for sid, s in list(self.sessions.items()):
            s.expire_viewers()
            if (not s.viewers and s.empty_since is not None
                    and self.clock() - s.empty_since >= self.settings.timeshift_grace_s):
                log.info("session %s: keine Zuschauer mehr, wird beendet", sid)
                await self.close(sid)

    # ---- API ------------------------------------------------------------
    def get(self, sid: str) -> Session:
        s = self.sessions.get(sid)
        if s is None:
            raise ApiError(404, "session_not_found", "Session unbekannt oder beendet")
        return s

    async def close(self, sid: str) -> None:
        s = self.sessions.pop(sid, None)
        if s is None:
            return
        self._by_key = {k: v for k, v in self._by_key.items() if v != sid}
        await s.stop()

    async def create(self, provider: str, channel_id: str, country: str | None,
                     window_s: int | None, client_id: str | None) -> tuple[Session, str, bool]:
        client_id = client_id or uuid.uuid4().hex[:12]
        key = (provider, str(channel_id), country or "")
        async with self._create_lock:
            sid = self._by_key.get(key)
            if sid and sid in self.sessions and self.sessions[sid].state in ("starting", "running"):
                s = self.sessions[sid]
                s.touch(client_id)
                return s, client_id, False

            if len(self.sessions) >= self.settings.timeshift_max_sessions:
                raise ApiError(503, "sessions_exhausted", "Maximale Zahl an Sessions erreicht")
            if self.store.total_bytes() >= self.settings.timeshift_max_bytes:
                raise ApiError(503, "disk_quota", "Speicherlimit für /timeshift erreicht")

            info = await self.backend.manifest(provider, channel_id, country)
            if info.drm_schemes is None:
                raise ApiError(409, "drm_unknown", "Backend lieferte keine DRM-Information")
            if info.drm_schemes - {"none"}:
                raise ApiError(409, "drm_not_supported",
                               "Geschützter Stream: " + ", ".join(sorted(info.drm_schemes - {"none"})))
            if info.stream_format not in ("hls", "dash"):
                raise ApiError(409, "format_not_supported", f"Format {info.stream_format!r} wird nicht unterstützt")
            origin = await self.backend.origin(provider, channel_id, country)

            cap = self.settings.timeshift_default_window_s
            window = max(10, min(window_s or cap, cap))
            sid = uuid.uuid4().hex[:12]
            s = Session(sid, provider, str(channel_id), country, window, info.stream_format,
                        origin, self.settings, self.store, self.fetcher, self.backend, self.clock)
            s.mirror = HlsMirror(s) if info.stream_format == "hls" else DashMirror(s)
            try:
                await s.start()
            except BaseException as e:
                await s.stop()
                if isinstance(e, ApiError):
                    raise
                if isinstance(e, asyncio.CancelledError):
                    raise
                raise ApiError(502, "origin_unavailable", str(e)) from e
            s.touch(client_id)
            METRICS.inc("ur_sessions_created_total")
            self.sessions[sid] = s
            self._by_key[key] = sid
            return s, client_id, True
