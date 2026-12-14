"""HLS: Origin-Playlists spiegeln und lokale Playlists rendern. Keine Konvertierung."""
import asyncio
import math
import os
from datetime import datetime, timezone
from urllib.parse import urlparse

import m3u8

from ..errors import ApiError
from ..metrics import METRICS
from .session import Segment, Session


def _ext(uri: str) -> str:
    ext = os.path.splitext(urlparse(uri).path)[1].lstrip(".").lower()
    return ext if ext.isalnum() and 0 < len(ext) <= 5 else "ts"


def _has_encryption(pl: m3u8.M3U8) -> bool:
    keys = [k for k in (pl.keys or []) if k is not None]
    keys += [k for k in (getattr(pl, "session_keys", None) or []) if k is not None]
    return any((k.method or "NONE").upper() != "NONE" for k in keys)


def _quote(v: str) -> str:
    return '"' + str(v).replace('"', "'") + '"'


class HlsTrack:
    def __init__(self, tid: str, kind: str, url: str, meta: dict | None = None):
        self.id = tid
        self.kind = kind            # video | audio
        self.url = url
        self.meta = meta or {}      # name, language, default, autoselect
        self.segments: list[Segment] = []
        self.next_n = 0
        self.last_seq: int | None = None
        self.init_uris: list[str] = []
        self.version = 3
        self.pending_discont = False

    def duration(self) -> float:
        return sum(s.duration for s in self.segments)


class HlsMirror:
    def __init__(self, s: Session):
        self.s = s
        self.tracks: dict[str, HlsTrack] = {}
        self.variant: dict = {}
        self.group_id = "aud"
        self.master_version = 6
        self._master_variant_index = 0

    # ---- Aufbau ---------------------------------------------------------
    async def _load_master(self) -> tuple[list[tuple[str, str, str, dict]], dict, m3u8.M3U8]:
        url = self.s.origin.manifest_url
        text = await self.s.fetch_manifest(url)
        self.s.dump("origin-master.m3u8", text)
        pl = m3u8.loads(text, uri=url)
        if _has_encryption(pl):
            raise ApiError(409, "drm_not_supported", "HLS-Playlist ist verschlüsselt")
        specs: list[tuple[str, str, str, dict]] = []
        variant: dict = {}
        if pl.is_variant:
            best = max(pl.playlists, key=lambda p: p.stream_info.bandwidth or 0)
            si = best.stream_info
            variant = {"bandwidth": si.bandwidth, "resolution": si.resolution,
                       "codecs": si.codecs, "audio": si.audio,
                       "frame_rate": getattr(si, "frame_rate", None)}
            specs.append(("v0", "video", best.absolute_uri, {}))
            n = 0
            for m in pl.media:
                if (m.type or "").upper() != "AUDIO" or not m.uri:
                    continue
                if si.audio and m.group_id != si.audio:
                    continue
                specs.append((f"a{n}", "audio", m.absolute_uri, {
                    "name": m.name, "language": m.language,
                    "default": (m.default or "").upper() == "YES",
                    "autoselect": (m.autoselect or "").upper() == "YES",
                    "group": m.group_id}))
                n += 1
            subs = [m for m in pl.media if (m.type or "").upper() in ("SUBTITLES", "CLOSED-CAPTIONS")]
            if subs:
                self.s.dump("note.txt", f"{len(subs)} Untertitel-Renditions ignoriert")
        else:
            specs.append(("v0", "video", url, {}))
        return specs, variant, pl

    async def setup(self) -> None:
        specs, variant, _ = await self._load_master()
        self.variant = variant
        self.group_id = variant.get("audio") or "aud"
        for tid, kind, url, meta in specs:
            self.tracks[tid] = HlsTrack(tid, kind, url, meta)
        try:
            await asyncio.wait_for(
                asyncio.gather(*(self.poll_track(t) for t in self.tracks.values())),
                timeout=self.s.settings.ready_timeout_s)
        except (asyncio.TimeoutError, TimeoutError) as e:
            raise ApiError(502, "origin_unavailable", "Origin lieferte nicht rechtzeitig") from e
        except Exception as e:
            if isinstance(e, ApiError):
                raise
            raise ApiError(502, "origin_unavailable", str(e)) from e

    async def on_origin_refreshed(self) -> None:
        specs, _, _ = await self._load_master()
        for tid, _kind, url, _meta in specs:
            if tid in self.tracks:
                self.tracks[tid].url = url

    def pollers(self):
        return [(t.id, (lambda tr=t: self.poll_track(tr))) for t in self.tracks.values()]

    # ---- Polling --------------------------------------------------------
    async def poll_track(self, tr: HlsTrack) -> float:
        s = self.s
        text = await s.fetch_manifest(tr.url)
        if tr.next_n == 0:
            s.dump(f"origin-{tr.id}.m3u8", text)
        pl = m3u8.loads(text, uri=tr.url)
        if _has_encryption(pl):
            raise ApiError(409, "drm_not_supported", "HLS-Playlist ist verschlüsselt")
        tr.version = max(tr.version, pl.version or 3)
        wait = max(1.0, min(6.0, (pl.target_duration or 4) / 2))
        segs = pl.segments
        if not segs:
            return wait
        mseq = pl.media_sequence or 0
        top = mseq + len(segs) - 1
        discont = tr.pending_discont
        if tr.last_seq is not None and top < tr.last_seq:      # Origin-Neustart
            tr.last_seq = None
            discont = True
        new = [(mseq + i, sg) for i, sg in enumerate(segs)
               if tr.last_seq is None or mseq + i > tr.last_seq]
        if not new:
            return wait
        if tr.last_seq is not None and new[0][0] > tr.last_seq + 1:
            discont = True                                     # Lücke im Origin

        # PDT: aus dem Origin oder aus der Abrufzeit geschätzt
        durations = [sg.duration for _, sg in new]
        if tr.segments:
            base = tr.segments[-1].pdt + tr.segments[-1].duration
        else:
            base = s.clock() - sum(durations)
        ts_list: list[float] = []
        cursor = base
        for _, sg in new:
            if sg.program_date_time is not None:
                cursor = sg.program_date_time.timestamp()
            else:
                s.pdt_synthesized = True
            ts_list.append(cursor)
            cursor += sg.duration

        # Init-Segmente (EXT-X-MAP)
        for _, sg in new:
            init = sg.init_section
            if init and init.absolute_uri not in tr.init_uris:
                data = await s.fetch_segment(init.absolute_uri,
                                             getattr(init, "byterange", None))
                await s.store.write(s.id, tr.id, f"init-{len(tr.init_uris)}.mp4", data)
                tr.init_uris.append(init.absolute_uri)

        results = await asyncio.gather(
            *(s.fetch_segment(sg.absolute_uri, sg.byterange) for _, sg in new),
            return_exceptions=True)
        for (seq, sg), ts, data in zip(new, ts_list, results):
            if isinstance(data, BaseException):
                if isinstance(data, asyncio.CancelledError):
                    raise data
                s.segments_skipped += 1
                METRICS.inc("ur_segments_skipped_total", fmt="hls")
                discont = True
                continue
            n = tr.next_n
            tr.next_n += 1
            seg = Segment(key=str(n), duration=sg.duration, ext=_ext(sg.uri), pdt=ts,
                          discontinuity=discont,
                          init_id=(tr.init_uris.index(sg.init_section.absolute_uri)
                                   if sg.init_section else None))
            seg.size = await s.store.write(s.id, tr.id, seg.filename, data)
            METRICS.inc("ur_segments_mirrored_total", fmt="hls")
            tr.segments.append(seg)
            discont = False
        tr.pending_discont = discont
        tr.last_seq = new[-1][0]
        self._evict_window(tr)
        s.enforce_quota()
        return wait

    # ---- Eviction -------------------------------------------------------
    def _drop_first(self, tr: HlsTrack) -> None:
        seg = tr.segments.pop(0)
        self.s.store.remove(self.s.id, tr.id, seg.filename)

    def _evict_window(self, tr: HlsTrack) -> None:
        while len(tr.segments) > 1 and tr.duration() - tr.segments[0].duration >= self.s.window_s:
            self._drop_first(tr)

    def evict_oldest(self) -> bool:
        cands = [t for t in self.tracks.values() if len(t.segments) > 1]
        if not cands:
            return False
        tr = min(cands, key=lambda t: t.segments[0].pdt or 0)
        self._drop_first(tr)
        return True

    # ---- Anzeige --------------------------------------------------------
    def buffer_range(self) -> tuple[float | None, float | None]:
        v = self.tracks.get("v0")
        if not v or not v.segments:
            return None, None
        return v.segments[0].pdt, v.segments[-1].pdt + v.segments[-1].duration

    def tracks_info(self) -> list[dict]:
        out = []
        for t in self.tracks.values():
            info = {"id": t.id, "type": t.kind}
            if t.meta.get("language"):
                info["language"] = t.meta["language"]
            if t.meta.get("name"):
                info["name"] = t.meta["name"]
            out.append(info)
        return out

    # ---- Rendern --------------------------------------------------------
    def render_master(self) -> str:
        lines = ["#EXTM3U", f"#EXT-X-VERSION:{max(6, self.master_version)}",
                 "#EXT-X-INDEPENDENT-SEGMENTS"]
        audio = [t for t in self.tracks.values() if t.kind == "audio"]
        for t in audio:
            attrs = [f"TYPE=AUDIO", f"GROUP-ID={_quote(self.group_id)}",
                     f"NAME={_quote(t.meta.get('name') or t.id)}"]
            if t.meta.get("language"):
                attrs.append(f"LANGUAGE={_quote(t.meta['language'])}")
            attrs.append("DEFAULT=YES" if t.meta.get("default") else "DEFAULT=NO")
            attrs.append("AUTOSELECT=YES" if t.meta.get("autoselect", True) else "AUTOSELECT=NO")
            attrs.append(f"URI={_quote(f't/{t.id}.m3u8')}")
            lines.append("#EXT-X-MEDIA:" + ",".join(attrs))
        v = self.variant
        attrs = [f"BANDWIDTH={v.get('bandwidth') or 1}"]
        if v.get("resolution"):
            attrs.append("RESOLUTION=%dx%d" % tuple(v["resolution"]))
        if v.get("codecs"):
            attrs.append(f"CODECS={_quote(v['codecs'])}")
        if v.get("frame_rate"):
            attrs.append(f"FRAME-RATE={v['frame_rate']}")
        if audio:
            attrs.append(f"AUDIO={_quote(self.group_id)}")
        lines.append("#EXT-X-STREAM-INF:" + ",".join(attrs))
        lines.append("t/v0.m3u8")
        return "\n".join(lines) + "\n"

    def render_track(self, tid: str) -> str | None:
        tr = self.tracks.get(tid)
        if tr is None:
            return None
        segs = list(tr.segments)
        target = max([math.ceil(sg.duration) for sg in segs] + [1])
        first = int(segs[0].key) if segs else tr.next_n
        lines = ["#EXTM3U", f"#EXT-X-VERSION:{7 if tr.init_uris else tr.version}",
                 f"#EXT-X-TARGETDURATION:{target}", f"#EXT-X-MEDIA-SEQUENCE:{first}"]
        prev_init: int | None = None
        for i, sg in enumerate(segs):
            if sg.discontinuity and i > 0:
                lines.append("#EXT-X-DISCONTINUITY")
            if sg.init_id is not None and sg.init_id != prev_init:
                lines.append(f'#EXT-X-MAP:URI="{tr.id}/init-{sg.init_id}.mp4"')
                prev_init = sg.init_id
            if (i == 0 or sg.discontinuity) and sg.pdt is not None:
                dt = datetime.fromtimestamp(sg.pdt, timezone.utc)
                lines.append("#EXT-X-PROGRAM-DATE-TIME:" + dt.strftime("%Y-%m-%dT%H:%M:%S.") +
                             f"{dt.microsecond // 1000:03d}Z")
            lines.append(f"#EXTINF:{sg.duration:.3f},")
            lines.append(f"{tr.id}/{sg.filename}")
        return "\n".join(lines) + "\n"
