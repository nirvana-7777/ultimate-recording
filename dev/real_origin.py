"""Fake-Origin mit echtem Medienmaterial (siehe make_media.sh): live fortschreitendes HLS und DASH."""
import copy
import math
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path

import m3u8
from aiohttp import web

NS = "urn:mpeg:dash:schema:mpd:2011"
ET.register_namespace("", NS)
MEDIA = Path(__file__).parent / "media"


def q(t):
    return f"{{{NS}}}{t}"


class RealOrigin:
    """Gleiche Schnittstelle wie tests.fakes.FakeOrigin für das Fake-Backend."""

    def __init__(self, start_head=4, window=5, tick_s=2.0):
        self.token = "dev"
        self.base = ""
        self.window = window
        self.tick_s = tick_s
        self.channels = {"hls": {"kind": "hls", "head": start_head}, "dash": {"kind": "dash", "head": start_head}}
        # HLS-Spuren aus den von ffmpeg erzeugten Playlists
        self.hls: dict[str, list[tuple[str, float]]] = {}
        for t in ("v", "a_de", "a_en"):
            pl = m3u8.load(str(MEDIA / "hls" / f"{t}.m3u8"))
            self.hls[t] = [(Path(s.uri).name, s.duration) for s in pl.segments]
        self.total = min(len(v) for v in self.hls.values())
        # DASH: Zeitleisten je Representation aus dem statischen MPD
        self.dash_root = ET.parse(MEDIA / "dash" / "manifest.mpd").getroot()
        self.dash_timelines: dict[str, list[tuple[int, int]]] = {}
        for rep in self.dash_root.iter(q("Representation")):
            segs, t = [], 0
            for s in rep.find(q("SegmentTemplate")).find(q("SegmentTimeline")).findall(q("S")):
                t = int(s.get("t", t))
                for _ in range(int(s.get("r", 0)) + 1):
                    segs.append((t, int(s.get("d"))))
                    t += int(s.get("d"))
            self.dash_timelines[rep.get("id")] = segs
        # Medienzeit 0 liegt so weit zurück, dass das Head-Segment "jetzt" ist
        self.base_epoch = time.time() - (start_head + 1) * 2.0

    def url_path(self, name):
        return f"/hls/master.m3u8" if name == "hls" else "/dash/manifest.mpd"

    def app(self):
        app = web.Application()
        app.router.add_get("/hls/master.m3u8", self.hls_master)
        app.router.add_get("/hls/{track}.m3u8", self.hls_media)
        app.router.add_get("/hls/{name}.ts", self.file_hls)
        app.router.add_get("/hls_vod/master.m3u8", self.vod_master)
        app.router.add_get("/hls_vod/{track}.m3u8", self.vod_media)
        app.router.add_get("/hls_vod/{name}.ts", self.file_hls)
        app.router.add_get("/dash/manifest.mpd", self.dash_mpd)
        app.router.add_get("/dash/{name}.m4s", self.file_dash)
        return app

    async def tick(self):
        import asyncio
        while True:
            await asyncio.sleep(self.tick_s)
            for c in self.channels.values():
                c["head"] = min(c["head"] + 1, self.total - 1)

    # ---- HLS -------------------------------------------------------------
    async def hls_master(self, request):
        return web.Response(text="\n".join([
            "#EXTM3U",
            '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud",NAME="Deutsch",LANGUAGE="de",DEFAULT=YES,AUTOSELECT=YES,URI="a_de.m3u8"',
            '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud",NAME="English",LANGUAGE="en",DEFAULT=NO,AUTOSELECT=YES,URI="a_en.m3u8"',
            '#EXT-X-STREAM-INF:BANDWIDTH=900000,RESOLUTION=640x360,CODECS="avc1.42c01e,mp4a.40.2",AUDIO="aud"',
            "v.m3u8"]) + "\n")

    async def hls_media(self, request):
        track = request.match_info["track"]
        segs = self.hls[track]
        head = self.channels["hls"]["head"]
        first = max(0, head - self.window + 1)
        lines = ["#EXTM3U", "#EXT-X-VERSION:3", "#EXT-X-TARGETDURATION:3", f"#EXT-X-MEDIA-SEQUENCE:{first}"]
        start = self.base_epoch + sum(d for _, d in segs[:first])
        for i in range(first, head + 1):
            if i == first:
                dt = datetime.fromtimestamp(start, timezone.utc)
                lines.append("#EXT-X-PROGRAM-DATE-TIME:" + dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z")
            lines += [f"#EXTINF:{segs[i][1]:.6f},", segs[i][0]]
        return web.Response(text="\n".join(lines) + "\n")

    async def vod_master(self, request):
        """Statische Fassung (Catchup): alle Segmente, mit ENDLIST."""
        return await self.hls_master(request)

    async def vod_media(self, request):
        segs = self.hls[request.match_info["track"]]
        lines = ["#EXTM3U", "#EXT-X-VERSION:3", "#EXT-X-TARGETDURATION:3", "#EXT-X-MEDIA-SEQUENCE:0",
                 "#EXT-X-PLAYLIST-TYPE:VOD"]
        for name, dur in segs:
            lines += [f"#EXTINF:{dur:.6f},", name]
        lines.append("#EXT-X-ENDLIST")
        return web.Response(text="\n".join(lines) + "\n")

    async def file_hls(self, request):
        return web.FileResponse(MEDIA / "hls" / f"{request.match_info['name']}.ts")

    # ---- DASH ------------------------------------------------------------
    async def dash_mpd(self, request):
        root = copy.deepcopy(self.dash_root)
        head = self.channels["dash"]["head"]
        first = max(0, head - self.window + 1)
        ast = datetime.fromtimestamp(self.base_epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        root.set("type", "dynamic")
        root.attrib.pop("mediaPresentationDuration", None)
        root.set("availabilityStartTime", ast)
        root.set("minimumUpdatePeriod", "PT2S")
        root.set("timeShiftBufferDepth", "PT30S")
        root.set("publishTime", datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
        for rep in root.iter(q("Representation")):
            tmpl = rep.find(q("SegmentTemplate"))
            tl = tmpl.find(q("SegmentTimeline"))
            for s in list(tl):
                tl.remove(s)
            tmpl.set("startNumber", str(first + 1))
            for t, d in self.dash_timelines[rep.get("id")][first:head + 1]:
                ET.SubElement(tl, q("S"), {"t": str(t), "d": str(d)})
        return web.Response(body=ET.tostring(root, encoding="utf-8", xml_declaration=True),
                            content_type="application/dash+xml")

    async def file_dash(self, request):
        return web.FileResponse(MEDIA / "dash" / f"{request.match_info['name']}.m4s")
