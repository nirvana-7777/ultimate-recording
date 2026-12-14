"""Eine Timeshift-Session: Zustand, Spiegel-Loops, Eviction."""
import asyncio
import logging
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

from ..backend_client import BackendClient, OriginInfo
from ..config import Settings
from ..errors import ApiError
from ..metrics import METRICS
from .fetch import FetchError, Fetcher
from .store import Store

log = logging.getLogger("ur.session")


@dataclass
class Segment:
    key: str                    # Dateiname ohne Endung
    duration: float             # Sekunden
    ext: str
    size: int = 0
    pdt: float | None = None    # Epoch-Sekunden des Segmentstarts (HLS)
    discontinuity: bool = False
    init_id: int | None = None
    t: int | None = None        # DASH: Startzeit in Timescale-Einheiten
    d: int | None = None        # DASH: Dauer in Timescale-Einheiten

    @property
    def filename(self) -> str:
        return f"{self.key}.{self.ext}"


_SECRET = re.compile(r"(token|hdnts|signature|sig|key|auth|hmac)=([^&\s\"']+)", re.I)


def redact(text: str) -> str:
    return _SECRET.sub(r"\1=REDACTED", text)


class Session:
    def __init__(self, sid: str, provider: str, channel_id: str, country: str | None,
                 window_s: int, fmt: str, origin: OriginInfo, settings: Settings,
                 store: Store, fetcher: Fetcher, backend: BackendClient, clock=time.time):
        self.id = sid
        self.provider = provider
        self.channel_id = channel_id
        self.country = country
        self.window_s = window_s
        self.fmt = fmt
        self.origin = origin
        self.settings = settings
        self.store = store
        self.fetcher = fetcher
        self.backend = backend
        self.clock = clock

        self.state = "starting"          # starting | running | failed | closed
        self.error: str | None = None
        self.created_at = clock()
        self.viewers: dict[str, float] = {}
        self.empty_since: float | None = clock()
        self.segments_skipped = 0
        self.pdt_synthesized = False
        self.mirror = None
        self._tasks: list[asyncio.Task] = []
        self._refresh_lock = asyncio.Lock()
        self._last_refresh = 0.0
        self.quota_bytes = max(1, settings.timeshift_max_bytes // max(1, settings.timeshift_max_sessions))

    # ---- Viewer ---------------------------------------------------------
    def touch(self, client_id: str) -> None:
        self.viewers[client_id] = self.clock()
        self.empty_since = None

    def drop_viewer(self, client_id: str) -> None:
        self.viewers.pop(client_id, None)
        self._check_empty()

    def expire_viewers(self) -> None:
        cutoff = self.clock() - self.settings.viewer_timeout_s
        for cid in [c for c, ts in self.viewers.items() if ts < cutoff]:
            del self.viewers[cid]
        self._check_empty()

    def _check_empty(self) -> None:
        if not self.viewers and self.empty_since is None:
            self.empty_since = self.clock()

    # ---- Lebenszyklus ---------------------------------------------------
    async def start(self) -> None:
        self.store.prepare(self.id)
        await self.mirror.setup()
        self.state = "running"
        for name, poll in self.mirror.pollers():
            self._tasks.append(asyncio.create_task(self._loop(name, poll), name=f"{self.id}:{name}"))

    async def stop(self) -> None:
        self.state = "closed"
        for t in self._tasks:
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
        self.store.remove_session(self.id)

    def fail(self, message: str) -> None:
        if self.state != "failed":
            log.error("session %s failed: %s", self.id, message)
            METRICS.inc("ur_sessions_failed_total")
        self.state = "failed"
        self.error = message

    async def _loop(self, name: str, poll) -> None:
        failing_since: float | None = None
        delay = 1.0
        while self.state in ("starting", "running"):
            try:
                wait = await poll()
                failing_since, delay = None, 1.0
                wait = self.settings.poll_interval_override_s or wait or 2.0
            except ApiError as e:           # z. B. Verschlüsselung tauchte auf
                self.fail(f"{e.code}: {e.message}")
                return
            except FetchError as e:
                METRICS.inc("ur_origin_errors_total")
                if e.status in (401, 403):
                    await self.refresh_origin()
                failing_since = failing_since or self.clock()
                if self.clock() - failing_since > self.settings.origin_dead_s:
                    self.fail(f"origin_unavailable: {name}: {e}")
                    return
                wait = min(delay, 30.0)
                delay = min(delay * 2, 30.0)
                log.warning("session %s %s: %s (retry in %.1fs)", self.id, name, e, wait)
            except asyncio.CancelledError:
                raise
            except Exception as e:           # nie die Loop sterben lassen
                log.exception("session %s %s: unerwarteter Fehler", self.id, name)
                failing_since = failing_since or self.clock()
                wait = min(delay, 30.0)
                delay = min(delay * 2, 30.0)
            await asyncio.sleep(wait)

    async def refresh_origin(self) -> None:
        """401/403: Token erneuert? Origin-Daten neu vom Backend holen."""
        async with self._refresh_lock:
            if self.clock() - self._last_refresh < 2:
                return
            self._last_refresh = self.clock()
            try:
                self.origin = await self.backend.origin(self.provider, self.channel_id, self.country)
                await self.mirror.on_origin_refreshed()
                log.info("session %s: Origin-Daten erneuert", self.id)
            except Exception as e:
                log.warning("session %s: Erneuern fehlgeschlagen: %s", self.id, e)

    # ---- Fetch-Helfer ---------------------------------------------------
    async def fetch_manifest(self, url: str) -> str:
        data = await self.fetcher.get(url, headers=self.origin.manifest_headers)
        return data.decode("utf-8", "replace")

    async def fetch_segment(self, url: str, byterange: str | None = None) -> bytes:
        last: FetchError | None = None
        for attempt in range(3):
            try:
                return await self.fetcher.get(url, headers=self.origin.segment_headers, byterange=byterange)
            except FetchError as e:
                last = e
                if e.status in (401, 403):
                    await self.refresh_origin()
                await asyncio.sleep(0.05 * (attempt + 1))
        raise last  # type: ignore[misc]

    # ---- Eviction -------------------------------------------------------
    def enforce_quota(self) -> None:
        while self.store.session_bytes(self.id) > self.quota_bytes:
            if not self.mirror.evict_oldest():
                break

    def dump(self, name: str, content: str) -> None:
        d = self.settings.debug_dump_dir
        if not d:
            return
        try:
            p = Path(d) / self.id
            p.mkdir(parents=True, exist_ok=True)
            (p / name).write_text(redact(content))
        except OSError:
            log.warning("debug dump failed", exc_info=True)

    # ---- Anzeige --------------------------------------------------------
    def info(self) -> dict:
        start, end = self.mirror.buffer_range()
        return {
            "session_id": self.id,
            "provider": self.provider,
            "channel_id": self.channel_id,
            "format": self.fmt,
            "state": self.state,
            "error": self.error,
            "window_s": self.window_s,
            "buffer_start": start,
            "buffer_end": end,
            "bytes": self.store.session_bytes(self.id),
            "viewers": len(self.viewers),
            "segments_skipped": self.segments_skipped,
            "tracks": self.mirror.tracks_info(),
        }
