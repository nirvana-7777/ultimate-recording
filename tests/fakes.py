"""Fake-Backend und Fake-Origin (HLS und DASH) für Tests ohne echten Provider."""
import asyncio
import base64
import json
import time
from datetime import datetime, timezone

from aiohttp import web

SEG = 2.0                      # Segmentdauer in Sekunden
AST = "2026-12-11T00:00:00Z"
AST_EPOCH = datetime(2026, 12, 11, tzinfo=timezone.utc).timestamp()


def seg_bytes(track: str, key) -> bytes:
    return (f"{track}:{key}:".encode()) * 20


class FakeOrigin:
    def __init__(self):
        self.token = "t1"
        self.channels: dict[str, dict] = {}
        self.base = ""

    # ---- Konfiguration ---------------------------------------------------
    def add_hls(self, name, audios=("de", "en"), head=4, window=5, encrypted=False,
                fmp4=False, pdt=True):
        self.channels[name] = dict(kind="hls", audios=list(audios), head=head, window=window,
                                   encrypted=encrypted, fmp4=fmp4, pdt=pdt)

    def add_dash(self, name, mode="timeline", audios=("de", "en"), head=4, window=5,
                 protected=False, segment_base=False, static=False, period2_from=None):
        self.channels[name] = dict(kind="dash", mode=mode, audios=list(audios), head=head,
                                   window=window, protected=protected, segment_base=segment_base,
                                   static=static, period2_from=period2_from,
                                   ast=time.time() - 120 if mode == "number" else AST_EPOCH)

    def rotate_token(self, new="t2"):
        self.token = new

    def url_path(self, name):
        c = self.channels[name]
        return f"/hls/{name}/master.m3u8" if c["kind"] == "hls" else f"/dash/{name}/manifest.mpd"

    # ---- Routen ----------------------------------------------------------
    def app(self) -> web.Application:
        app = web.Application()
        app.router.add_get("/hls/{ch}/master.m3u8", self.hls_master)
        app.router.add_get("/hls/{ch}/init.mp4", self.hls_init)
        app.router.add_get("/hls/{ch}/{track}.m3u8", self.hls_media)
        app.router.add_get("/hls/{ch}/{track}/{name}", self.hls_seg)
        app.router.add_get("/dash/{ch}/manifest.mpd", self.dash_mpd)
        app.router.add_get("/dash/{ch}/{rep}/{name}", self.dash_seg)
        return app

    def _auth(self, request):
        if request.headers.get("X-Token") != self.token:
            raise web.HTTPForbidden()

    # ---- HLS -------------------------------------------------------------
    async def hls_master(self, request):
        self._auth(request)
        c = self.channels[request.match_info["ch"]]
        lines = ["#EXTM3U"]
        for i, lang in enumerate(c["audios"]):
            lines.append(f'#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud",NAME="{lang}",LANGUAGE="{lang}",'
                         f'DEFAULT={"YES" if i == 0 else "NO"},AUTOSELECT=YES,URI="a_{lang}.m3u8"')
        lines.append('#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="sub",NAME="de",LANGUAGE="de",URI="s_de.m3u8"')
        lines += ['#EXT-X-STREAM-INF:BANDWIDTH=2000000,RESOLUTION=1280x720,CODECS="avc1.4d401f,mp4a.40.2",AUDIO="aud"',
                  "v720.m3u8",
                  '#EXT-X-STREAM-INF:BANDWIDTH=5000000,RESOLUTION=1920x1080,CODECS="avc1.640028,mp4a.40.2",AUDIO="aud"',
                  "v1080.m3u8"]
        return web.Response(text="\n".join(lines) + "\n")

    async def hls_media(self, request):
        self._auth(request)
        name = request.match_info["ch"]
        c = self.channels[name]
        first = max(0, c["head"] - c["window"] + 1)
        ext = "m4s" if c["fmp4"] else "ts"
        lines = ["#EXTM3U", f"#EXT-X-VERSION:{7 if c['fmp4'] else 3}", f"#EXT-X-TARGETDURATION:{int(SEG)}",
                 f"#EXT-X-MEDIA-SEQUENCE:{first}"]
        if c["encrypted"]:
            lines.append('#EXT-X-KEY:METHOD=AES-128,URI="key.bin"')
        if c["fmp4"]:
            lines.append('#EXT-X-MAP:URI="init.mp4"')
        track = request.match_info["track"]
        for seq in range(first, c["head"] + 1):
            if c["pdt"] and seq == first:
                dt = datetime.fromtimestamp(AST_EPOCH + seq * SEG, timezone.utc)
                lines.append("#EXT-X-PROGRAM-DATE-TIME:" + dt.strftime("%Y-%m-%dT%H:%M:%S.000Z"))
            lines += [f"#EXTINF:{SEG:.3f},", f"{track}/{seq}.{ext}"]
        return web.Response(text="\n".join(lines) + "\n")

    async def hls_init(self, request):
        self._auth(request)
        return web.Response(body=seg_bytes("init", "init"))

    async def hls_seg(self, request):
        self._auth(request)
        name = request.match_info["name"]
        track = request.match_info["track"]
        if name.startswith("init"):
            return web.Response(body=seg_bytes(track, "init"))
        return web.Response(body=seg_bytes(track, name.split(".")[0]))

    # ---- DASH ------------------------------------------------------------
    def _reps(self, c):
        yield "video", None, [("v1080", 5_000_000, {"width": "1920", "height": "1080", "codecs": "avc1.640028"}),
                              ("v720", 2_000_000, {"width": "1280", "height": "720", "codecs": "avc1.4d401f"})]
        for lang in c["audios"]:
            yield "audio", lang, [(f"a_{lang}", 128_000, {"codecs": "mp4a.40.2", "audioSamplingRate": "48000"})]

    async def dash_mpd(self, request):
        self._auth(request)
        c = self.channels[request.match_info["ch"]]
        first = max(0, c["head"] - c["window"] + 1)
        ast = AST if c["mode"] == "timeline" else datetime.fromtimestamp(c["ast"], timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        typ = "static" if c["static"] else "dynamic"
        out = [f'<?xml version="1.0"?><MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="{typ}" '
               f'profiles="urn:mpeg:dash:profile:isoff-live:2011" minBufferTime="PT2S" '
               f'availabilityStartTime="{ast}" minimumUpdatePeriod="PT1S" timeShiftBufferDepth="PT30S">']
        p2 = c["period2_from"]
        periods = [("p0", 0.0, 0, first, (p2 - 1) if p2 is not None else c["head"])]
        if p2 is not None and c["head"] >= p2:
            periods.append(("p1", p2 * SEG, int(p2 * SEG * 1000), max(first, p2), c["head"]))
        for pid, pstart, pto, n0, n1 in periods:
            out.append(f'<Period id="{pid}" start="PT{pstart}S">')
            for ctype, lang, reps in self._reps(c):
                lang_attr = f' lang="{lang}"' if lang else ""
                out.append(f'<AdaptationSet contentType="{ctype}" mimeType="{ctype}/mp4"{lang_attr}>')
                if c["protected"]:
                    out.append('<ContentProtection schemeIdUri="urn:uuid:edef8ba9-79d6-4ace-a3c8-27dcd51d21ed"/>')
                if lang:
                    out.append('<Role schemeIdUri="urn:mpeg:dash:role:2011" value="main"/>')
                for rid, bw, extra in reps:
                    attrs = " ".join(f'{k}="{v}"' for k, v in extra.items())
                    out.append(f'<Representation id="{rid}" bandwidth="{bw}" {attrs}>')
                    if c["segment_base"]:
                        out.append('<SegmentBase indexRange="0-100"/>')
                    elif c["mode"] == "timeline":
                        out.append(f'<SegmentTemplate timescale="1000" presentationTimeOffset="{pto}" '
                                   f'initialization="$RepresentationID$/init.mp4" '
                                   f'media="$RepresentationID$/seg_$Time$.m4s"><SegmentTimeline>')
                        out.append(f'<S t="{n0 * 2000}" d="2000" r="{max(0, n1 - n0)}"/>')
                        out.append('</SegmentTimeline></SegmentTemplate>')
                    else:
                        out.append('<SegmentTemplate timescale="1000" duration="2000" startNumber="1" '
                                   'initialization="$RepresentationID$/init.mp4" '
                                   'media="$RepresentationID$/seg_$Number$.m4s"/>')
                    out.append('</Representation>')
                out.append('</AdaptationSet>')
            out.append('</Period>')
        out.append('</MPD>')
        return web.Response(text="".join(out), content_type="application/dash+xml")

    async def dash_seg(self, request):
        self._auth(request)
        return web.Response(body=seg_bytes(request.match_info["rep"], request.match_info["name"]))


def ts_packets(n: int, first: int = 0) -> bytes:
    """n gültige 188-Byte-TS-Pakete (Sync-Byte 0x47), mit laufender Nummer."""
    return b"".join(b"\x47" + i.to_bytes(4, "big") + bytes(183) for i in range(first, first + n))


class FakeConverter:
    """Stand-in für den hls-converter: Bearer-Auth, Catchup-Parameter, steuerbares Fehlverhalten."""

    def __init__(self):
        self.token = "conv"
        self.behaviors: list[str] = []            # pro Aufruf eins, danach default
        self.default = "ok"
        self.calls: list[dict] = []
        self.active = 0
        self.max_active = 0
        self.packets = 800
        self.body: bytes | None = None             # wenn gesetzt, liefert "ok" im Catchup diese Bytes

    def app(self) -> web.Application:
        app = web.Application()
        app.router.add_get("/api/providers/{p}/channels/{c}/stream/index.ts", self.stream)
        return app

    async def stream(self, request):
        auth = request.headers.get("Authorization", "")
        self.calls.append({"query": dict(request.query), "auth": auth, "channel": request.match_info["c"],
                           "t": time.time()})
        if not auth.startswith("Bearer "):
            return web.json_response({"error": "missing bearer token"}, status=401)
        if auth[7:] != self.token:
            return web.json_response({"error": "invalid token"}, status=403)
        mode = self.behaviors.pop(0) if self.behaviors else self.default
        if mode == "ok" and "start_time" not in request.query:
            mode = "live"                                  # ohne Catchup-Parameter ist der Stream endlos
        if mode == "404":
            return web.json_response({"error": "backend returned HTTP 404", "hint": "no manifest"}, status=404)
        if mode == "drm":
            return web.json_response({"error": "backend returned HTTP 400",
                                      "hint": "Widevine/PlayReady content cannot be converted."}, status=400)
        if mode == "empty":
            return web.Response(body=b"", content_type="video/mp2t")
        if mode == "garbage":
            return web.Response(body=b"\x00" * 1000, content_type="video/mp2t")
        resp = web.StreamResponse(headers={"Content-Type": "video/mp2t"})
        await resp.prepare(request)
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            if mode in ("live", "live_cut"):                  # läuft, bis der Client trennt (oder 30 Pakete)
                i = 0
                while True:
                    await resp.write(ts_packets(10, i))
                    i += 10
                    if mode == "live_cut" and i >= 30:
                        request.transport.abort()
                        return resp
                    await asyncio.sleep(0.1)
            if mode == "truncate":
                await resp.write(ts_packets(100))
                request.transport.abort()
                return resp
            data = self.body if self.body is not None else ts_packets(self.packets)
            step = 188 * 50
            for i in range(0, len(data), step):
                await resp.write(data[i:i + step])
                if mode == "slow":
                    await asyncio.sleep(0.1)
            await resp.write_eof()
        except (ConnectionError, asyncio.CancelledError, RuntimeError):
            pass
        finally:
            self.active -= 1
        return resp


class FakeBackend:
    def __init__(self, origin: FakeOrigin):
        self.origin = origin
        self.drm: dict[str, dict | None] = {}     # None = Header weglassen
        self.converter_base: str | None = None
        self.timeshift: dict[str, int] = {}

    def app(self) -> web.Application:
        app = web.Application()
        app.router.add_get("/api/providers/{p}/channels/{c}/manifest", self.manifest)
        app.router.add_get("/api/providers/{p}/channels/{c}/manifest/url", self.manifest_url)
        return app

    async def manifest(self, request):
        name = request.match_info["c"]
        if name not in self.origin.channels:
            raise web.HTTPNotFound()
        fmt = self.origin.channels[name]["kind"]
        headers = {"x-kodi-stream-format": fmt}
        drm = self.drm.get(name, {"none": {}})
        if drm is not None:
            headers["x-kodi-drm-configs"] = base64.b64encode(json.dumps(drm).encode()).decode()
        body = {"stream_format": fmt, "manifest_url": "ignored",
                "timeshift_seconds": self.timeshift.get(name, 7200), "ts_stream_url": None,
                "ts_catchup_stream_url_template": None}
        if self.converter_base:
            base = f"{self.converter_base}/api/providers/{request.match_info['p']}/channels/{name}/stream/index.ts"
            body["ts_stream_url"] = base
            body["ts_catchup_stream_url_template"] = base + "?start_time={start_time}&end_time={end_time}"
        return web.json_response(body, headers=headers)

    async def manifest_url(self, request):
        name = request.match_info["c"]
        if name not in self.origin.channels:
            raise web.HTTPNotFound()
        h = {"X-Token": self.origin.token}
        return web.json_response({"manifest_url": self.origin.base + self.origin.url_path(name),
                                  "manifest_headers": h, "segment_headers": h})


async def start(app: web.Application, port: int = 0, host: str = "127.0.0.1"):
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, host, port)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    return runner, f"http://{host}:{port}"
