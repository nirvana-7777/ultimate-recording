"""DASH (ungeschützt): Segmente spiegeln und ein eigenes dynamisches MPD schreiben.

Unterstützt wird SegmentTemplate mit SegmentTimeline oder fester duration.
Keine Konvertierung: nur Bytes der Segmente und ein neu geschriebenes Manifest.
"""
import asyncio
import copy
import math
import os
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timezone
from urllib.parse import urljoin, urlparse

from ..errors import ApiError
from ..metrics import METRICS
from .session import Segment, Session

NS = "urn:mpeg:dash:schema:mpd:2011"
ET.register_namespace("", NS)


def q(tag: str) -> str:
    return f"{{{NS}}}{tag}"


_ISO = re.compile(r"^P(?:(\d+(?:\.\d+)?)D)?(?:T(?:(\d+(?:\.\d+)?)H)?(?:(\d+(?:\.\d+)?)M)?(?:(\d+(?:\.\d+)?)S)?)?$")


def parse_iso_duration(v: str | None) -> float | None:
    if not v:
        return None
    m = _ISO.match(v.strip())
    if not m:
        return None
    d, h, mi, s = (float(x) if x else 0.0 for x in m.groups())
    return d * 86400 + h * 3600 + mi * 60 + s


def parse_datetime(v: str | None) -> float:
    if not v:
        return 0.0
    return datetime.fromisoformat(v.replace("Z", "+00:00")).astimezone(timezone.utc).timestamp()


_TMPL = re.compile(r"\$(RepresentationID|Number|Bandwidth|Time)?(%0\d+d)?\$")


def expand_template(tmpl: str, rep_id: str, number: int | None = None,
                    bandwidth: int | None = None, time: int | None = None) -> str:
    values = {"RepresentationID": rep_id, "Number": number, "Bandwidth": bandwidth, "Time": time}

    def sub(m: re.Match) -> str:
        name, fmt = m.group(1), m.group(2)
        if name is None:
            return "$"
        val = values[name]
        if val is None:
            return m.group(0)
        return (fmt % val) if fmt else str(val)

    return _TMPL.sub(sub, tmpl)


def _baseurl(el: ET.Element) -> str:
    b = el.find(q("BaseURL"))
    return (b.text or "").strip() if b is not None and b.text else ""


_SEGMENT_TAGS = {q("SegmentTemplate"), q("SegmentBase"), q("SegmentList"),
                 q("BaseURL"), q("ContentProtection"), q("Representation")}


def _clean(el: ET.Element) -> ET.Element:
    """Kopie ohne Whitespace-Reste aus dem Origin-XML."""
    c = copy.deepcopy(el)
    for e in c.iter():
        e.tail = None
        if e.text is not None and not e.text.strip():
            e.text = None
    return c


@dataclass
class TrackPeriod:
    timescale: int
    pto: int
    init_name: str | None
    ext: str
    aset_attrs: dict
    aset_children: list
    rep_attrs: dict
    rep_children: list
    segs: list[Segment] = field(default_factory=list)
    last_end: int | None = None


@dataclass
class LocalPeriod:
    idx: int
    origin_id: str
    start: float
    tracks: dict[str, TrackPeriod] = field(default_factory=dict)


class DashMirror:
    def __init__(self, s: Session):
        self.s = s
        self.periods: list[LocalPeriod] = []
        self.track_keys: dict[tuple, str] = {}
        self.track_meta: dict[str, dict] = {}
        self.ast_str = "1970-01-01T00:00:00Z"
        self.ast = 0.0
        self.profiles = "urn:mpeg:dash:profile:isoff-live:2011"
        self.min_buffer = "PT2S"
        self.min_update = 2.0
        self.seg_hint = 2.0
        self._first = True

    # ---- Aufbau ---------------------------------------------------------
    async def setup(self) -> None:
        try:
            await asyncio.wait_for(self.poll(), timeout=self.s.settings.ready_timeout_s)
        except (asyncio.TimeoutError, TimeoutError) as e:
            raise ApiError(502, "origin_unavailable", "Origin lieferte nicht rechtzeitig") from e
        except ApiError:
            raise
        except Exception as e:
            raise ApiError(502, "origin_unavailable", str(e)) from e

    def pollers(self):
        return [("mpd", self.poll)]

    async def on_origin_refreshed(self) -> None:
        return None

    # ---- Auswahl --------------------------------------------------------
    @staticmethod
    def _ctype(aset: ET.Element) -> str:
        c = aset.get("contentType") or (aset.get("mimeType") or "").split("/")[0]
        if not c:
            rep = aset.find(q("Representation"))
            c = ((rep.get("mimeType") if rep is not None else "") or "").split("/")[0]
        return c

    def _select(self, period: ET.Element):
        vids, auds = [], {}
        for aset in period.findall(q("AdaptationSet")):
            reps = aset.findall(q("Representation"))
            if not reps:
                continue
            best = max(reps, key=lambda r: int(r.get("bandwidth") or 0))
            ctype = self._ctype(aset)
            if ctype == "video":
                vids.append((aset, best))
            elif ctype == "audio":
                role = aset.find(q("Role"))
                key = ("audio", aset.get("lang") or "", role.get("value") if role is not None else "")
                tid = self.track_keys.get(key)
                if tid is None:
                    tid = f"a{sum(1 for k in self.track_keys if k[0] == 'audio')}"
                    self.track_keys[key] = tid
                    self.track_meta[tid] = {"kind": "audio", "language": aset.get("lang")}
                cur = auds.get(tid)
                if cur is None or int(best.get("bandwidth") or 0) > int(cur[1].get("bandwidth") or 0):
                    auds[tid] = (aset, best)
        out = []
        if vids:
            aset, rep = max(vids, key=lambda x: int(x[1].get("bandwidth") or 0))
            self.track_meta.setdefault("v0", {"kind": "video"})
            out.append(("v0", aset, rep))
        out += [(tid, a, r) for tid, (a, r) in sorted(auds.items())]
        return out

    # ---- Template / Segmentliste -----------------------------------------
    @staticmethod
    def _template(aset: ET.Element, rep: ET.Element):
        ta, tr = aset.find(q("SegmentTemplate")), rep.find(q("SegmentTemplate"))
        if ta is None and tr is None:
            raise ApiError(409, "format_not_supported",
                           "nur SegmentTemplate wird unterstützt (SegmentBase/SegmentList nicht)")
        attrs = {**(ta.attrib if ta is not None else {}), **(tr.attrib if tr is not None else {})}
        timeline = None
        for t in (tr, ta):
            if t is not None and t.find(q("SegmentTimeline")) is not None:
                timeline = t.find(q("SegmentTimeline"))
                break
        return attrs, timeline

    def _enumerate(self, attrs: dict, timeline, pstart: float, tsbd: float):
        ts = int(attrs.get("timescale") or 1)
        pto = int(attrs.get("presentationTimeOffset") or 0)
        start_number = int(attrs.get("startNumber") or 1)
        segs: list[tuple[int, int, int]] = []
        if timeline is not None:
            t: int | None = None
            number = start_number
            for sel in timeline.findall(q("S")):
                if sel.get("t") is not None:
                    t = int(sel.get("t"))
                elif t is None:
                    t = pto
                d = int(sel.get("d"))
                r = max(0, int(sel.get("r") or 0))     # r=-1 (offen) wird nicht unterstützt
                for _ in range(r + 1):
                    segs.append((t, d, number))
                    t += d
                    number += 1
        elif attrs.get("duration"):
            dur = int(attrs["duration"])
            seg_s = dur / ts
            now = self.s.clock()
            last = math.floor((now - self.ast - pstart) / seg_s) - 1
            first = max(0, last - math.ceil(tsbd / seg_s) + 1)
            for idx in range(first, last + 1):
                segs.append((pto + idx * dur, dur, start_number + idx))
        else:
            raise ApiError(409, "format_not_supported", "SegmentTemplate ohne Timeline und duration")
        return ts, pto, segs

    # ---- Polling --------------------------------------------------------
    async def poll(self) -> float:
        s = self.s
        text = await s.fetch_manifest(s.origin.manifest_url)
        if self._first:
            s.dump("origin.mpd", text)
        try:
            root = ET.fromstring(text)
        except ET.ParseError as e:
            raise ApiError(502, "origin_unavailable", f"MPD nicht lesbar: {e}") from e
        if next(root.iter(q("ContentProtection")), None) is not None:
            raise ApiError(409, "drm_not_supported", "MPD enthält ContentProtection")
        if root.get("type") != "dynamic":
            raise ApiError(409, "format_not_supported", "nur dynamische (Live-)MPDs werden unterstützt")

        self.ast_str = root.get("availabilityStartTime") or self.ast_str
        self.ast = parse_datetime(self.ast_str)
        self.profiles = root.get("profiles") or self.profiles
        self.min_buffer = root.get("minBufferTime") or self.min_buffer
        self.min_update = parse_iso_duration(root.get("minimumUpdatePeriod")) or self.min_update
        tsbd = parse_iso_duration(root.get("timeShiftBufferDepth")) or 60.0
        mpd_base = urljoin(s.origin.manifest_url, _baseurl(root))

        prev_end = 0.0
        new_work = []
        for i, period in enumerate(root.findall(q("Period"))):
            pid = period.get("id") or f"idx{i}"
            pstart = parse_iso_duration(period.get("start"))
            pstart = prev_end if pstart is None else pstart
            prev_end = pstart + (parse_iso_duration(period.get("duration")) or 0.0)
            lp = next((p for p in self.periods if p.origin_id == pid), None)
            pbase = urljoin(mpd_base, _baseurl(period))
            for tid, aset, rep in self._select(period):
                if lp is None:
                    lp = LocalPeriod(idx=(self.periods[-1].idx + 1) if self.periods else 0,
                                     origin_id=pid, start=pstart)
                    self.periods.append(lp)
                new_work.append(self._mirror_rep(lp, tid, aset, rep, pbase, pstart, tsbd))
        await asyncio.gather(*new_work)
        self._first = False
        self._evict_window()
        s.enforce_quota()
        return max(1.0, min(6.0, self.min_update))

    async def _mirror_rep(self, lp: LocalPeriod, tid: str, aset, rep, pbase: str,
                          pstart: float, tsbd: float) -> None:
        s = self.s
        attrs, timeline = self._template(aset, rep)
        ts, pto, segs = self._enumerate(attrs, timeline, pstart, tsbd)
        base = urljoin(urljoin(pbase, _baseurl(aset)), _baseurl(rep))
        rep_id = rep.get("id") or tid
        bw = int(rep.get("bandwidth") or 0)
        media = attrs.get("media")
        if not media:
            raise ApiError(409, "format_not_supported", "SegmentTemplate ohne media")

        tp = lp.tracks.get(tid)
        if tp is None:
            init_name = None
            if attrs.get("initialization"):
                init_url = urljoin(base, expand_template(attrs["initialization"], rep_id, bandwidth=bw))
                data = await s.fetch_segment(init_url)
                init_name = f"init-{lp.idx}.mp4"
                await s.store.write(s.id, tid, init_name, data)
            sample = expand_template(media, rep_id, number=1, bandwidth=bw, time=0)
            ext = os.path.splitext(urlparse(sample).path)[1].lstrip(".").lower()
            ext = ext if ext.isalnum() and 0 < len(ext) <= 5 else "m4s"
            tp = TrackPeriod(
                timescale=ts, pto=pto, init_name=init_name, ext=ext,
                aset_attrs={k: v for k, v in aset.attrib.items() if k != "id"},
                aset_children=[_clean(c) for c in aset if c.tag not in _SEGMENT_TAGS],
                rep_attrs=dict(rep.attrib),
                rep_children=[_clean(c) for c in rep if c.tag not in _SEGMENT_TAGS])
            lp.tracks[tid] = tp

        new = [(t, d, n) for t, d, n in segs if tp.last_end is None or t >= tp.last_end]
        if not new:
            return
        results = await asyncio.gather(*(
            s.fetch_segment(urljoin(base, expand_template(media, rep_id, number=n, bandwidth=bw, time=t)))
            for t, d, n in new), return_exceptions=True)
        for (t, d, n), data in zip(new, results):
            if isinstance(data, BaseException):
                if isinstance(data, asyncio.CancelledError):
                    raise data
                s.segments_skipped += 1
                METRICS.inc("ur_segments_skipped_total", fmt="dash")
                continue
            seg = Segment(key=f"{lp.idx}_{t}", duration=d / ts, ext=tp.ext, t=t, d=d)
            seg.size = await s.store.write(s.id, tid, seg.filename, data)
            METRICS.inc("ur_segments_mirrored_total", fmt="dash")
            tp.segs.append(seg)
            self.seg_hint = max(1.0, seg.duration)
        tp.last_end = max(t + d for t, d, _ in new)

    # ---- Eviction -------------------------------------------------------
    def _pres_start(self, lp: LocalPeriod, tp: TrackPeriod, sg: Segment) -> float:
        return lp.start + (sg.t - tp.pto) / tp.timescale

    def _pres_end(self, lp: LocalPeriod, tp: TrackPeriod, sg: Segment) -> float:
        return lp.start + (sg.t + sg.d - tp.pto) / tp.timescale

    def _all(self):
        for lp in self.periods:
            for tid, tp in lp.tracks.items():
                yield lp, tid, tp

    def _drop(self, lp: LocalPeriod, tid: str, tp: TrackPeriod) -> None:
        sg = tp.segs.pop(0)
        self.s.store.remove(self.s.id, tid, sg.filename)
        self._cleanup_periods()

    def _cleanup_periods(self) -> None:
        for lp in list(self.periods[:-1]):       # letzte Period bleibt immer
            if all(not tp.segs for tp in lp.tracks.values()):
                for tid, tp in lp.tracks.items():
                    if tp.init_name:
                        self.s.store.remove(self.s.id, tid, tp.init_name)
                self.periods.remove(lp)

    def _evict_window(self) -> None:
        ends = [self._pres_end(lp, tp, tp.segs[-1]) for lp, _, tp in self._all() if tp.segs]
        if not ends:
            return
        horizon = max(ends) - self.s.window_s
        for lp, tid, tp in list(self._all()):
            while len(tp.segs) > 1 and self._pres_end(lp, tp, tp.segs[0]) < horizon:
                self._drop(lp, tid, tp)

    def evict_oldest(self) -> bool:
        cands = [(lp, tid, tp) for lp, tid, tp in self._all() if len(tp.segs) > 1]
        if not cands:
            return False
        lp, tid, tp = min(cands, key=lambda c: self._pres_start(c[0], c[2], c[2].segs[0]))
        self._drop(lp, tid, tp)
        return True

    # ---- Anzeige --------------------------------------------------------
    def buffer_range(self) -> tuple[float | None, float | None]:
        starts, ends = [], []
        for lp, tid, tp in self._all():
            if tid == "v0" and tp.segs:
                starts.append(self._pres_start(lp, tp, tp.segs[0]))
                ends.append(self._pres_end(lp, tp, tp.segs[-1]))
        if not starts:
            return None, None
        return self.ast + min(starts), self.ast + max(ends)

    def tracks_info(self) -> list[dict]:
        out = []
        for tid, meta in sorted(self.track_meta.items(), key=lambda kv: (kv[0] != "v0", kv[0])):
            info = {"id": tid, "type": meta["kind"]}
            if meta.get("language"):
                info["language"] = meta["language"]
            out.append(info)
        return out

    # ---- Rendern --------------------------------------------------------
    def render_mpd(self) -> str:
        now = datetime.fromtimestamp(self.s.clock(), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        root = ET.Element(q("MPD"), {
            "type": "dynamic", "profiles": self.profiles, "minBufferTime": self.min_buffer,
            "availabilityStartTime": self.ast_str, "publishTime": now,
            "timeShiftBufferDepth": f"PT{self.s.window_s + 60}S",
            "minimumUpdatePeriod": f"PT{max(1.0, self.seg_hint):.0f}S"})
        order = sorted(self.track_meta, key=lambda t: (t != "v0", t))
        for lp in self.periods:
            if not any(tp.segs for tp in lp.tracks.values()):
                continue
            per = ET.SubElement(root, q("Period"), {"id": f"p{lp.idx}", "start": f"PT{lp.start:.3f}S"})
            for n, tid in enumerate(order):
                tp = lp.tracks.get(tid)
                if tp is None or not tp.segs:
                    continue
                aset = ET.SubElement(per, q("AdaptationSet"), {**tp.aset_attrs, "id": str(n)})
                for c in tp.aset_children:
                    aset.append(copy.deepcopy(c))
                rep = ET.SubElement(aset, q("Representation"), dict(tp.rep_attrs))
                for c in tp.rep_children:
                    rep.append(copy.deepcopy(c))
                st = {"timescale": str(tp.timescale),
                      "media": f"t/{tid}/{lp.idx}_$Time$.{tp.ext}"}
                if tp.pto:
                    st["presentationTimeOffset"] = str(tp.pto)
                if tp.init_name:
                    st["initialization"] = f"t/{tid}/{tp.init_name}"
                tmpl = ET.SubElement(rep, q("SegmentTemplate"), st)
                tl = ET.SubElement(tmpl, q("SegmentTimeline"))
                run: list[int] | None = None          # [t, d, r]
                for sg in tp.segs:
                    if run and sg.d == run[1] and sg.t == run[0] + run[1] * (run[2] + 1):
                        run[2] += 1
                        continue
                    if run:
                        self._emit_s(tl, run)
                    run = [sg.t, sg.d, 0]
                if run:
                    self._emit_s(tl, run)
        return ET.tostring(root, encoding="utf-8", xml_declaration=True).decode()

    @staticmethod
    def _emit_s(tl: ET.Element, run: list[int]) -> None:
        a = {"t": str(run[0]), "d": str(run[1])}
        if run[2]:
            a["r"] = str(run[2])
        ET.SubElement(tl, q("S"), a)
