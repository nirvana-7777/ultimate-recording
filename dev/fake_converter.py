"""Fake-Converter mit echtem ffmpeg-Remux (wie der hls-converter: -c copy, alle Audiospuren, Ausgabe MPEG-TS)."""
import asyncio

from aiohttp import web

TOKEN = "dev"


def make_app(origin_base: str) -> web.Application:
    async def stream(request: web.Request):
        if request.headers.get("Authorization") != f"Bearer {TOKEN}":
            return web.json_response({"error": "invalid token"}, status=403)
        # Catchup (start_time) = statische Fassung des Origin, sonst der Live-Stream mit wachsendem Rand
        src = f"{origin_base}/hls_vod/master.m3u8" if "start_time" in request.query else f"{origin_base}/hls/master.m3u8"
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg", "-nostdin", "-loglevel", "error", "-i", src, "-map", "0:v:0?", "-map", "0:a?",
            "-c", "copy", "-f", "mpegts", "pipe:1", stdout=asyncio.subprocess.PIPE)
        resp = web.StreamResponse(headers={"Content-Type": "video/mp2t"})
        await resp.prepare(request)
        try:
            while chunk := await proc.stdout.read(64 * 1024):
                await resp.write(chunk)
            await resp.write_eof()
        finally:
            if proc.returncode is None:
                proc.kill()
            await proc.wait()
        return resp

    app = web.Application()
    app.router.add_get("/api/providers/{p}/channels/{c}/stream/index.ts", stream)
    return app
