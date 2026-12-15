"""Aufnahmen: Planung (auto/catchup/live), Catchup-Download und Live-Capture über den hls-converter.

Es gibt keinen eigenen TS-Konverter: Der Dienst schreibt nur die Bytes, die der Converter liefert.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

import aiohttp

from ..backend_client import BackendClient, ManifestInfo
from ..config import Settings
from ..errors import ApiError
from .db import RecordingDb
from .naming import recording_path
from ..metrics import METRICS
from .tsindex import NotIndexable, build_index, render_playlist

log = logging.getLogger("ur.recording")

ACTIVE = ("scheduled", "recording", "finalizing", "waiting_catchup", "downloading")
TS_PACKET = 188


class Permanent(Exception):
    """Fehler, bei dem weitere Versuche sinnlos sind."""
    def __init__(self, code: str, message: str = ""):
        super().__init__(message or code)
        self.code = code


class Transient(Exception):
    """Catchup/Stream (noch) nicht verfügbar o. ä.; später erneut versuchen."""


class Truncated(Transient):
    """Download brach ab oder lieferte kein gültiges TS; zählt gegen die Wiederholungen."""


def _is_drm_text(text: str) -> bool:
    t = text.lower()
    return any(w in t for w in ("widevine", "playready", "drm"))


def classify_converter_error(status: int, body: bytes) -> Exception:
    text = body.decode("utf-8", "replace")[:500]
    try:
        data = json.loads(text)
        text = " ".join(str(data.get(k, "")) for k in ("error", "hint")) or text
    except (ValueError, AttributeError):
        pass
    if status in (401, 403) and ("token" in text.lower() or "bearer" in text.lower()):
        return Permanent("converter_auth", f"Converter lehnt das Token ab (HTTP {status}): {text}")
    if status == 400 and _is_drm_text(text):
        return Permanent("drm_not_supported", text)
    return Transient(f"Converter HTTP {status}: {text}")


def valid_ts(path: Path) -> bool:
    """Plausibilitätsprüfung ohne Konvertierung: ganze 188-Byte-Pakete mit Sync-Byte 0x47."""
    size = path.stat().st_size
    if size == 0 or size % TS_PACKET:
        return False
    with open(path, "rb") as f:
        first = f.read(1)
        f.seek(size - TS_PACKET)
        last = f.read(1)
    return first == b"\x47" and last == b"\x47"


@dataclass
class Plan:
    mode: str                  # catchup | live
    requested: str
    reason: str
    window_s: int
    padding_start: int
    padding_end: int
    ready_at: float            # catchup: Sendungsende + Verzögerung, live: Beginn der Aufnahme
    deadline: float            # catchup: Ende des Fensters, live: Ende der Aufnahme
    info: ManifestInfo


class RecordingManager:
    def __init__(self, settings: Settings, backend: BackendClient, http: aiohttp.ClientSession,
                 db: RecordingDb, clock=time.time):
        self.s = settings
        self.backend = backend
        self.http = http
        self.db = db
        self.clock = clock
        self._tasks: dict[str, asyncio.Task] = {}
        self._stop: dict[str, asyncio.Event] = {}
        self._index_locks: dict[str, asyncio.Lock] = {}
        self._housekeeper: asyncio.Task | None = None
        self._slots = asyncio.Semaphore(settings.max_parallel_recordings)
        self._capture_slots = asyncio.Semaphore(max(1, settings.max_parallel_captures))

    # ---- Lebenszyklus ---------------------------------------------------
    async def start(self) -> None:
        """Nach einem Neustart offene Jobs fortsetzen.

        Live-Aufnahmen mit gültigen Teildateien setzen die Aufnahme fort (die Lücke wird vermerkt),
        halbe Catchup-Downloads werden verworfen und neu gestartet.
        """
        for row in self.db.list():
            if row["status"] not in ACTIVE:
                continue
            if row["mode"] == "live" and row["status"] in ("recording", "finalizing") and self._existing_parts(row):
                self.db.update(row["id"], status="scheduled")
            else:
                self._remove_parts(row)
                fresh = "scheduled" if row["mode"] == "live" else "waiting_catchup"
                self.db.update(row["id"], status=fresh, parts=0, gaps=None)
            self._spawn(row["id"])
        await self.sweep(min_age_s=0)
        self._housekeeper = asyncio.create_task(self._housekeeping_loop(), name="housekeeping")

    async def shutdown(self) -> None:
        if self._housekeeper:
            self._housekeeper.cancel()
            await asyncio.gather(self._housekeeper, return_exceptions=True)
        tasks = list(self._tasks.values())
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()

    def _spawn(self, rid: str) -> None:
        self._stop[rid] = asyncio.Event()
        self._tasks[rid] = asyncio.create_task(self._run(rid), name=f"rec:{rid}")
        self._tasks[rid].add_done_callback(lambda _t, rid=rid: (self._tasks.pop(rid, None), self._stop.pop(rid, None)))

    # ---- Anzeige --------------------------------------------------------
    def view(self, row: dict) -> dict:
        rel = None
        if row["path"]:
            try:
                rel = str(Path(row["path"]).relative_to(self.s.recordings_dir))
            except ValueError:
                rel = row["path"]
        live = row["mode"] == "live"
        begins = row["start_ts"] - row["padding_start"]
        ends = row["end_ts"] + row["padding_end"]
        return {
            "id": row["id"], "status": row["status"], "reason": row["reason"],
            "mode": row["mode"], "requested_mode": row["requested_mode"] or row["mode"],
            "provider": row["provider"], "channel_id": row["channel_id"], "epg_id": row["epg_id"],
            "epg_event_id": row["epg_event_id"], "ultimate_epg_id": row["ultimate_epg_id"],
            "title": row["title"], "thumbnail": row["thumbnail"], "start": row["start_ts"], "end": row["end_ts"],
            "padding_start": row["padding_start"], "padding_end": row["padding_end"],
            "path": rel, "size": row["size"], "attempts": row["attempts"],
            "parts": row["parts"], "gaps": json.loads(row["gaps"]) if row["gaps"] else [],
            "ready_at": begins if live else row["end_ts"] + self.s.catchup_delay_s,
            "deadline": ends if live else row["start_ts"] + row["window_s"] - self.s.catchup_safety_s,
        }

    def get(self, rid: str) -> dict:
        row = self.db.get(rid)
        if row is None:
            raise ApiError(404, "recording_not_found", "Aufnahme unbekannt")
        return row

    def list(self, status: str | None = None) -> list[dict]:
        return self.db.list(status)

    def list_active(self) -> list[dict]:
        return [r for r in self.db.list() if r["status"] in ACTIVE]

    # ---- Planung --------------------------------------------------------
    async def plan(self, provider: str, channel_id: str, start: int, end: int, *, country: str | None = None,
                   mode: str = "auto", padding_start: int | None = None, padding_end: int | None = None,
                   catchup_enabled: bool | None = None, catchup_window_s: int | None = None) -> Plan:
        if mode not in ("auto", "catchup", "live"):
            raise ApiError(422, "invalid_mode", f"unbekannter Modus {mode!r}")
        if end <= start:
            raise ApiError(422, "invalid_time_range", "end muss nach start liegen")
        info = await self.backend.manifest(provider, channel_id, country)
        if info.drm_schemes and any(_is_drm_text(x) for x in info.drm_schemes):
            raise ApiError(409, "drm_not_supported", "Geschützter Stream (Widevine/PlayReady) kann nicht aufgenommen werden")
        now = self.clock()
        ps = self.s.padding_start_s if padding_start is None else max(0, int(padding_start))
        pe = self.s.padding_end_s if padding_end is None else max(0, int(padding_end))
        # Catchup-Fenster = catchup_hours des Kanals laut Backend (vom Client als Sekunden mitgeschickt). Kein Fenster
        # oder 0 heißt: kein Catchup. Das Timeshift-Fenster (timeshift_seconds) ist der Live-DVR-Puffer, nicht Catchup.
        window = max(0, int(catchup_window_s or 0))
        s = self.s

        def catchup_error() -> ApiError | None:
            if not info.ts_catchup_template:
                return ApiError(409, "converter_not_configured",
                                "Backend liefert keine TS-Catchup-URL (TS_PROXY_URL im Backend setzen)")
            if window <= 0:
                return ApiError(409, "catchup_not_available", "Für diesen Kanal meldet das Backend kein Catchup")
            if catchup_enabled is False:
                return ApiError(409, "catchup_not_available", "Die Sendung ist nicht für Catchup freigegeben")
            if (end - start) + s.catchup_delay_s + s.catchup_safety_s > window:
                return ApiError(409, "catchup_not_possible",
                                f"Sendung ({(end - start) // 60} min) passt nicht ins Catchup-Fenster ({window // 60} min)")
            if now > start + window - s.catchup_safety_s:
                return ApiError(409, "catchup_window_expired", "Die Sendung liegt außerhalb des Catchup-Fensters")
            return None

        def live_error() -> ApiError | None:
            if not info.ts_stream_url:
                return ApiError(409, "converter_not_configured",
                                "Backend liefert keine TS-Stream-URL (TS_PROXY_URL im Backend setzen)")
            if now >= end + pe:
                return ApiError(409, "event_over", "Die Sendung ist vorbei, Live-Aufnahme nicht mehr möglich")
            return None

        c_err, l_err = catchup_error(), live_error()
        if mode == "catchup":
            chosen, why, err = "catchup", "Catchup (angefordert)", c_err
        elif mode == "live":
            chosen, why, err = "live", "Live (angefordert)", l_err
        elif c_err is None:
            chosen, err = "catchup", None
            why = f"Catchup, fertig etwa {max(0, int(end + s.catchup_delay_s - now)) // 60 + 1} min nach Sendungsende"
        elif l_err is None:
            chosen, err = "live", None
            why = f"Live, weil Catchup nicht geht: {c_err.message}"
        else:
            chosen = "catchup"                                    # Sendung vorbei: nur Catchup kam in Frage
            err = c_err if now >= end else l_err
        if err is not None:
            raise err
        if chosen == "catchup":
            return Plan("catchup", mode, why, window, 0, 0, end + s.catchup_delay_s,
                        start + window - s.catchup_safety_s, info)
        return Plan("live", mode, why, window, ps, pe, start - ps, end + pe, info)

    def _check_capture_conflict(self, provider: str, channel_id: str, begin: float, stop: float) -> None:
        items = [((r["provider"], r["channel_id"]), r["start_ts"] - r["padding_start"],
                  r["end_ts"] + r["padding_end"], r) for r in self.db.active_live()]
        mine = (provider, str(channel_id))
        items.append((mine, begin, stop, None))
        points = sorted({begin} | {st for _, st, en, _ in items if begin <= st < stop})
        for t in points:
            active = [(k, r) for k, st, en, r in items if st <= t < en]
            if len({k for k, _ in active}) > self.s.max_parallel_captures:
                others = sorted({r["title"] for _, r in active if r is not None})
                raise ApiError(409, "capture_conflict",
                               f"Mehr als {self.s.max_parallel_captures} Sender gleichzeitig aufzunehmen "
                               f"(Konflikt mit: {', '.join(others)})")

    # ---- Anlegen / Beenden -----------------------------------------------
    async def create(self, provider: str, channel_id: str, start: int, end: int, *, country: str | None = None,
                     epg_id: str | None = None, epg_event_id: str | None = None, ultimate_epg_id: str | None = None,
                     title: str | None = None, mode: str = "auto", padding_start: int | None = None,
                     padding_end: int | None = None, catchup_enabled: bool | None = None,
                     catchup_window_s: int | None = None, thumbnail: str | None = None) -> tuple[dict, bool]:
        if end > start:
            existing = self.db.find(provider, channel_id, start, end)
            if existing:
                return existing, False
        plan = await self.plan(provider, channel_id, start, end, country=country, mode=mode,
                               padding_start=padding_start, padding_end=padding_end, catchup_enabled=catchup_enabled,
                               catchup_window_s=catchup_window_s)
        if plan.mode == "live":
            self._check_capture_conflict(provider, channel_id, plan.ready_at, plan.deadline)
        rid = uuid.uuid4().hex[:12]
        self.db.insert({
            "id": rid, "provider": provider, "channel_id": str(channel_id), "country": country,
            "epg_id": epg_id, "epg_event_id": epg_event_id, "ultimate_epg_id": ultimate_epg_id,
            "title": title or "Aufnahme", "thumbnail": thumbnail, "start_ts": start, "end_ts": end, "mode": plan.mode,
            "requested_mode": plan.requested, "padding_start": plan.padding_start, "padding_end": plan.padding_end,
            "status": "scheduled" if plan.mode == "live" else "waiting_catchup", "window_s": plan.window_s})
        self._spawn(rid)
        return self.db.get(rid), True

    async def stop(self, rid: str) -> dict:
        """Live-Aufnahme jetzt beenden und behalten, was bis dahin aufgenommen wurde."""
        row = self.get(rid)
        if row["mode"] != "live" or row["status"] != "recording":
            raise ApiError(409, "not_recording", f"Keine laufende Live-Aufnahme (Status {row['status']})")
        ev = self._stop.get(rid)
        if ev:
            ev.set()
        return row

    async def delete(self, rid: str) -> None:
        row = self.get(rid)
        task = self._tasks.pop(rid, None)
        if task:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self._remove_parts(row)
        self._remove_files(row)
        self.db.delete(rid)

    # ---- Dateien --------------------------------------------------------
    @staticmethod
    def _remove_parts(row: dict) -> None:
        if row.get("path"):
            p = Path(row["path"])
            for f in p.parent.glob(p.name + ".part*"):
                f.unlink(missing_ok=True)

    @staticmethod
    def _remove_files(row: dict) -> None:
        if row.get("path"):
            p = Path(row["path"])
            p.unlink(missing_ok=True)
            p.with_suffix(".json").unlink(missing_ok=True)
            p.with_suffix(".m3u8").unlink(missing_ok=True)

    def _final_path(self, rid: str, row: dict) -> Path:
        if row.get("path"):
            return Path(row["path"])
        return recording_path(self.s.recordings_dir, row["provider"], row["channel_id"],
                              row["title"], row["start_ts"], rid)

    # ---- Ablauf eines Jobs ---------------------------------------------
    async def _sleep_until(self, ts: float) -> None:
        while (remaining := ts - self.clock()) > 0:
            await asyncio.sleep(min(remaining, 30.0))

    async def _run(self, rid: str) -> None:
        try:
            row = self.db.get(rid)
            if row["mode"] == "live":
                await self._run_live(rid)
            else:
                await self._run_catchup(rid)
        except asyncio.CancelledError:
            raise
        except Exception as e:                       # nie still sterben
            log.exception("recording %s: unerwarteter Fehler", rid)
            self._fail(rid, "internal_error", str(e))

    def _fail(self, rid: str, code: str, message: str) -> None:
        log.warning("recording %s fehlgeschlagen: %s: %s", rid, code, message)
        row = self.db.get(rid)
        if row:
            METRICS.inc("ur_recordings_finished_total", mode=row["mode"], status="failed")
            self._remove_parts(row)
            self.db.update(rid, status="failed", reason=f"{code}: {message}", finished=self.clock())

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self.s.converter_token}"} if self.s.converter_token else {}

    async def _manifest_info(self, row: dict) -> ManifestInfo:
        info = await self.backend.manifest(row["provider"], row["channel_id"], row["country"])
        if info.drm_schemes and any(_is_drm_text(x) for x in info.drm_schemes):
            raise Permanent("drm_not_supported", "Stream ist geschützt")
        return info

    # ---- Catchup --------------------------------------------------------
    async def _run_catchup(self, rid: str) -> None:
        row = self.db.get(rid)
        deadline = row["start_ts"] + row["window_s"] - self.s.catchup_safety_s
        await self._sleep_until(row["end_ts"] + self.s.catchup_delay_s)
        template: str | None = None
        truncated = 0
        last_error = ""
        while True:
            if self.clock() > deadline:
                self._fail(rid, "catchup_unavailable", last_error or "Catchup bis zum Fristende nicht verfügbar")
                return
            try:
                if template is None:
                    info = await self._manifest_info(row)
                    if not info.ts_catchup_template:
                        raise Permanent("converter_not_configured", "Backend liefert keine TS-Catchup-URL")
                    template = info.ts_catchup_template
                async with self._slots:
                    await self._download(rid, row, template)
                return
            except Permanent as e:
                self._fail(rid, e.code, str(e))
                return
            except Truncated as e:
                truncated += 1
                last_error = str(e)
                if truncated >= self.s.recording_retries:
                    self._fail(rid, "download_interrupted", f"{truncated} abgebrochene Versuche: {e}")
                    return
                self.db.update(rid, status="waiting_catchup", reason=last_error)
            except Transient as e:
                last_error = str(e)
                self.db.update(rid, status="waiting_catchup", reason=last_error)
            except ApiError as e:                        # Backend-Fehler beim Template: später erneut
                last_error = f"{e.code}: {e.message}"
                self.db.update(rid, status="waiting_catchup", reason=last_error)
            await asyncio.sleep(self.s.catchup_poll_s)

    def _catchup_url(self, row: dict, template: str) -> str:
        url = template.replace("{start_time}", str(row["start_ts"])).replace("{end_time}", str(row["end_ts"]))
        if row["epg_id"]:
            url += ("&" if "?" in url else "?") + "epg_id=" + quote(str(row["epg_id"]), safe="")
        return url

    def _check_space(self) -> None:
        self.s.recordings_dir.mkdir(parents=True, exist_ok=True)
        free = shutil.disk_usage(self.s.recordings_dir).free
        if free < self.s.min_free_bytes:
            raise Permanent("disk_full", f"nur noch {free // 1024**2} MB frei in /recordings")

    async def _download(self, rid: str, row: dict, template: str) -> None:
        self._check_space()
        final = self._final_path(rid, row)
        final.parent.mkdir(parents=True, exist_ok=True)
        part = Path(str(final) + ".part")
        attempts = row["attempts"] + 1
        self.db.update(rid, status="downloading", path=str(final), attempts=attempts, reason=None)
        row["attempts"], row["path"] = attempts, str(final)
        timeout = aiohttp.ClientTimeout(total=None, connect=15, sock_read=self.s.converter_read_timeout_s)
        size = 0
        try:
            async with self.http.get(self._catchup_url(row, template), headers=self._headers(), timeout=timeout) as r:
                if r.status != 200:
                    raise classify_converter_error(r.status, await r.content.read(4096))
                with open(part, "wb") as f:
                    async for chunk in r.content.iter_chunked(256 * 1024):
                        await asyncio.to_thread(f.write, chunk)
                        size += len(chunk)
        except (aiohttp.ClientPayloadError, aiohttp.ClientConnectionError, asyncio.TimeoutError, TimeoutError) as e:
            part.unlink(missing_ok=True)
            raise Truncated(f"Download abgebrochen: {e.__class__.__name__}: {e}") from e
        except BaseException:
            part.unlink(missing_ok=True)               # auch bei Abbruch/Cancel nichts liegen lassen
            raise
        if size == 0:
            part.unlink(missing_ok=True)
            raise Transient("Converter lieferte einen leeren Stream")
        if not valid_ts(part):
            part.unlink(missing_ok=True)
            raise Truncated(f"Datei ist kein vollständiger MPEG-TS-Stream ({size} Bytes)")
        os.replace(part, final)
        await self._finish(rid, row, final, size, attempts=attempts, parts=1, gaps=[], started=None, ended=None)

    async def _finish(self, rid: str, row: dict, final: Path, size: int, *, attempts: int, parts: int,
                      gaps: list, started: float | None, ended: float | None, note: str | None = None) -> None:
        sidecar = {"id": rid, "title": row["title"], "provider": row["provider"], "channel_id": row["channel_id"],
                   "epg_id": row["epg_id"], "epg_event_id": row["epg_event_id"], "ultimate_epg_id": row["ultimate_epg_id"],
                   "start": row["start_ts"], "end": row["end_ts"], "mode": row["mode"],
                   "padding_start": row["padding_start"], "padding_end": row["padding_end"],
                   "size": size, "attempts": attempts, "parts": parts, "gaps": gaps,
                   "captured_from": started, "captured_to": ended, "note": note, "completed": self.clock()}
        final.with_suffix(".json").write_text(json.dumps(sidecar, indent=2, ensure_ascii=False))
        self.db.update(rid, status="done", size=size, reason=note, finished=self.clock(), parts=parts,
                       gaps=json.dumps(gaps) if gaps else None, captured_from=started, captured_to=ended)
        await self._index_quietly(final)
        METRICS.inc("ur_recordings_finished_total", mode=row["mode"], status="done")
        METRICS.inc("ur_recorded_bytes_total", size, mode=row["mode"])
        log.info("recording %s fertig: %s (%d Bytes, %d Teile)", rid, final, size, parts)

    # ---- Aufräumen ------------------------------------------------------
    async def _housekeeping_loop(self) -> None:
        while True:
            await asyncio.sleep(self.s.housekeeping_interval_s)
            try:
                await self.sweep()
            except Exception:
                log.exception("housekeeping")

    async def sweep(self, min_age_s: float = 600) -> dict:
        """Alte Fehlschläge (und optional alte Aufnahmen) entfernen, verwaiste .part-Dateien löschen."""
        now = self.clock()
        removed = {"failed": 0, "recordings": 0, "orphans": 0}
        for row in self.db.list():
            age = now - (row["finished"] or now)
            if row["status"] == "failed" and self.s.failed_keep_days > 0 and age > self.s.failed_keep_days * 86400:
                self._remove_parts(row)
                self.db.delete(row["id"])
                removed["failed"] += 1
            elif row["status"] == "done" and self.s.recordings_keep_days > 0 and age > self.s.recordings_keep_days * 86400:
                self._remove_files(row)
                self.db.delete(row["id"])
                removed["recordings"] += 1
        active = [r["path"] + ".part" for r in self.db.list() if r["status"] in ACTIVE and r["path"]]
        base = self.s.recordings_dir
        if base.exists():
            for f in base.rglob("*.part*"):
                try:
                    if f.is_file() and not any(str(f).startswith(a) for a in active) and now - f.stat().st_mtime >= min_age_s:
                        f.unlink()
                        removed["orphans"] += 1
                except OSError:
                    pass
        if any(removed.values()):
            log.info("housekeeping: %s", removed)
        return removed

    # ---- Byte-Range-Index (Web-Wiedergabe) ------------------------------
    @staticmethod
    def _index_path(final: Path) -> Path:
        return final.with_suffix(".m3u8")

    def _write_index(self, final: Path) -> str:
        text = render_playlist(build_index(final), uri="file.ts")
        tmp = self._index_path(final).with_suffix(".m3u8.tmp")
        tmp.write_text(text)
        os.replace(tmp, self._index_path(final))
        return text

    async def _index_quietly(self, final: Path) -> None:
        """Beim Fertigstellen den Index bauen. Scheitert das, bleibt die Aufnahme trotzdem gültig."""
        try:
            await asyncio.to_thread(self._write_index, final)
        except NotIndexable as e:
            log.info("kein Byte-Range-Index für %s: %s", final.name, e)
        except Exception:
            log.warning("Index für %s fehlgeschlagen", final.name, exc_info=True)

    async def index_playlist(self, rid: str) -> str:
        """HLS-VOD-Playlist mit Byte-Ranges über die .ts-Datei; fehlt sie, wird sie jetzt gebaut."""
        row = self.get(rid)
        if row["status"] != "done" or not row["path"]:
            raise ApiError(409, "recording_not_ready", f"Status ist {row['status']}")
        final = Path(row["path"])
        idx = self._index_path(final)
        try:
            if idx.exists() and idx.stat().st_mtime >= final.stat().st_mtime:
                return idx.read_text()
            lock = self._index_locks.setdefault(rid, asyncio.Lock())
            async with lock:
                if idx.exists() and idx.stat().st_mtime >= final.stat().st_mtime:
                    return idx.read_text()
                return await asyncio.to_thread(self._write_index, final)
        except NotIndexable as e:
            raise ApiError(409, "not_indexable", str(e)) from e
        except FileNotFoundError as e:
            raise ApiError(404, "file_missing", "Aufnahmedatei fehlt") from e
        finally:
            self._index_locks.pop(rid, None)

    # ---- Live-Capture ---------------------------------------------------
    async def _run_live(self, rid: str) -> None:
        row = self.db.get(rid)
        begin = row["start_ts"] - row["padding_start"]
        stop_at = row["end_ts"] + row["padding_end"]
        await self._sleep_until(begin)
        existing = self._existing_parts(row)
        if self.clock() >= stop_at:
            if existing:                                  # Dienst war beim Ende nicht aktiv: behalten, was da ist
                final = Path(row["path"])
                gap = {"from": existing[-1].stat().st_mtime, "to": self.clock()}
                total = await asyncio.to_thread(self._concat, existing, final)
                await self._finish(rid, row, final, total, attempts=row["attempts"], parts=len(existing), gaps=[gap],
                                   started=row.get("captured_from"), ended=self.clock(),
                                   note="unvollständig: Dienst war beim Ende der Aufnahme nicht aktiv")
                self._remove_parts(row)
            else:
                self._fail(rid, "missed", "Aufnahmefenster verpasst (Dienst war nicht aktiv)")
            return
        url, last_error = None, ""
        while url is None:                                # Backend kurz nicht erreichbar: bis zum Ende erneut
            try:
                info = await self._manifest_info(row)
                if not info.ts_stream_url:
                    raise Permanent("converter_not_configured", "Backend liefert keine TS-Stream-URL")
                url = info.ts_stream_url
            except Permanent as e:
                self._fail(rid, e.code, str(e))
                return
            except ApiError as e:
                last_error = f"{e.code}: {e.message}"
                if self.clock() >= stop_at:
                    self._fail(rid, "stream_unavailable", last_error)
                    return
                await asyncio.sleep(min(5.0, self.s.live_reconnect_s))
        async with self._capture_slots:
            await self._capture(rid, row, url, stop_at, existing)

    async def _stream_into(self, r: aiohttp.ClientResponse, f, stop_at: float, stop_evt: asyncio.Event) -> tuple[int, str]:
        """Liest, bis die Aufnahme enden soll, der Stream endet oder stockt. -> (Bytes, Grund)"""
        size, last_data = 0, self.clock()
        while True:
            if stop_evt.is_set() or self.clock() >= stop_at:
                return size, "stop"
            wait = max(0.05, min(1.0, stop_at - self.clock()))
            try:
                chunk = await asyncio.wait_for(r.content.read(256 * 1024), wait)
            except asyncio.TimeoutError:
                if self.clock() - last_data > self.s.live_stall_s:
                    return size, "stall"
                continue
            if not chunk:
                return size, "eof"
            last_data = self.clock()
            await asyncio.to_thread(f.write, chunk)
            size += len(chunk)

    @staticmethod
    def _trim_to_packets(part: Path) -> int:
        """Einen mitten im Paket abgeschnittenen Stream auf ganze 188-Byte-Pakete kürzen."""
        size = part.stat().st_size
        keep = size - size % TS_PACKET
        if keep != size:
            os.truncate(part, keep)
        return keep

    def _existing_parts(self, row: dict) -> list[Path]:
        """Gültige Teildateien einer früheren Aufnahme (.part0, .part1, ...), nach Nummer sortiert."""
        if not row.get("path"):
            return []
        final = Path(row["path"])
        found = []
        for f in final.parent.glob(final.name + ".part*"):
            m = re.fullmatch(r"\.part(\d+)", f.name[len(final.name):])
            if m:
                found.append((int(m.group(1)), f))
        parts = []
        for _, f in sorted(found):
            ok = False
            try:
                if f.stat().st_size >= TS_PACKET:
                    self._trim_to_packets(f)
                    with open(f, "rb") as fh:
                        ok = fh.read(1) == b"\x47"
            except OSError:
                ok = False
            if ok:
                parts.append(f)
            else:
                f.unlink(missing_ok=True)
        return parts

    async def _capture(self, rid: str, row: dict, url: str, stop_at: float, existing: list[Path] | None = None) -> None:
        try:
            self._check_space()
        except Permanent as e:
            self._fail(rid, e.code, str(e))
            return
        final = self._final_path(rid, row)
        final.parent.mkdir(parents=True, exist_ok=True)
        stop_evt = self._stop.get(rid) or asyncio.Event()
        parts: list[Path] = list(existing or [])
        gaps: list[dict] = json.loads(row["gaps"]) if row.get("gaps") else []
        seq = max([int(p.name.rsplit(".part", 1)[1]) for p in parts], default=-1) + 1
        started = row.get("captured_from") or self.clock()
        self.db.update(rid, status="recording", path=str(final), reason=None, captured_from=started, parts=len(parts))
        last_data = self.clock()
        lost_at: float | None = parts[-1].stat().st_mtime if parts else None     # Neustart: Lücke ab dem letzten Byte
        last_error = ""
        attempts = row["attempts"]
        timeout = aiohttp.ClientTimeout(total=None, connect=15, sock_read=self.s.converter_read_timeout_s)
        try:
            while self.clock() < stop_at and not stop_evt.is_set():
                if self.clock() - last_data > self.s.live_giveup_s:
                    break
                part = Path(f"{final}.part{seq}")
                seq += 1
                reason, size = "error", 0
                try:
                    attempts += 1
                    async with self.http.get(url, headers=self._headers(), timeout=timeout) as r:
                        if r.status != 200:
                            raise classify_converter_error(r.status, await r.content.read(4096))
                        if lost_at is not None:
                            gaps.append({"from": lost_at, "to": self.clock()})
                            lost_at = None
                        with open(part, "wb") as f:
                            size, reason = await self._stream_into(r, f, stop_at, stop_evt)
                except Permanent as e:
                    if not parts and not part.exists():
                        self._fail(rid, e.code, str(e))
                        return
                    last_error = str(e)
                    break
                except (Transient, aiohttp.ClientError, asyncio.TimeoutError, TimeoutError) as e:
                    last_error = f"{e.__class__.__name__}: {e}"
                    reason = "error"
                    if part.exists():
                        size = part.stat().st_size
                if part.exists():
                    kept = self._trim_to_packets(part) if size else 0
                    with open(part, "rb") as pf:
                        sync_ok = pf.read(1) == b"\x47"
                    if kept and sync_ok:
                        parts.append(part)
                        last_data = self.clock()
                    else:
                        part.unlink(missing_ok=True)
                if reason == "stop":
                    break
                if lost_at is None and parts:
                    lost_at = self.clock()
                self.db.update(rid, attempts=attempts, parts=len(parts), gaps=json.dumps(gaps) if gaps else None,
                               reason=last_error or reason)
                await asyncio.sleep(self.s.live_reconnect_s)
            ended = self.clock()
            if not parts:
                self._fail(rid, "stream_unavailable", last_error or "Converter lieferte keine Daten")
                return
            self.db.update(rid, status="finalizing", attempts=attempts, parts=len(parts))
            total = await asyncio.to_thread(self._concat, parts, final)
            note = None
            if self.clock() < stop_at - 2 and not stop_evt.is_set():
                note = f"unvollständig: Stream endete vorzeitig ({last_error or 'keine Daten'})"
            elif gaps:
                note = f"{len(gaps)} Unterbrechung(en)"
            await self._finish(rid, row, final, total, attempts=attempts, parts=len(parts), gaps=gaps,
                               started=started, ended=ended, note=note)
        except asyncio.CancelledError:
            raise
        finally:
            if self.db.get(rid) and self.db.get(rid)["status"] == "done":
                for p in Path(final).parent.glob(final.name + ".part*"):
                    p.unlink(missing_ok=True)

    @staticmethod
    def _concat(parts: list[Path], final: Path) -> int:
        """TS ist byteweise verkettbar: Teile ohne Umcodieren zusammenhängen."""
        tmp = final.with_name(final.name + ".partall")
        with open(tmp, "wb") as out:
            for p in parts:
                with open(p, "rb") as src:
                    shutil.copyfileobj(src, out)
        os.replace(tmp, final)
        return final.stat().st_size
