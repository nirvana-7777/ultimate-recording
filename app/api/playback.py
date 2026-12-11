import re

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, Response

from ..errors import ApiError

router = APIRouter(prefix="/api/v1/sessions")

_TRACK = re.compile(r"^[a-z]\d{1,2}$")
_NAME = re.compile(r"^[A-Za-z0-9_\-]+\.[A-Za-z0-9]{1,5}$")
_TYPES = {"ts": "video/mp2t", "m4s": "video/mp4", "mp4": "video/mp4", "aac": "audio/aac",
          "m4a": "audio/mp4", "mp3": "audio/mpeg", "ac3": "audio/ac3", "ec3": "audio/eac3"}
_NO_STORE = {"Cache-Control": "no-store"}


def _session(request: Request, sid: str, fmt: str):
    s = request.app.state.manager.get(sid)
    if s.fmt != fmt:
        raise ApiError(404, "wrong_format", f"Session liefert {s.fmt}, nicht {fmt}")
    return s


@router.get("/{sid}/master.m3u8")
async def master(sid: str, request: Request):
    s = _session(request, sid, "hls")
    return Response(s.mirror.render_master(), media_type="application/vnd.apple.mpegurl", headers=_NO_STORE)


@router.get("/{sid}/manifest.mpd")
async def mpd(sid: str, request: Request):
    s = _session(request, sid, "dash")
    return Response(s.mirror.render_mpd(), media_type="application/dash+xml", headers=_NO_STORE)


@router.get("/{sid}/t/{track}.m3u8")
async def track_playlist(sid: str, track: str, request: Request):
    s = _session(request, sid, "hls")
    text = s.mirror.render_track(track) if _TRACK.match(track) else None
    if text is None:
        raise ApiError(404, "track_not_found")
    return Response(text, media_type="application/vnd.apple.mpegurl", headers=_NO_STORE)


@router.get("/{sid}/t/{track}/{name}")
async def segment(sid: str, track: str, name: str, request: Request):
    s = request.app.state.manager.get(sid)
    if not _TRACK.match(track) or not _NAME.match(name):
        raise ApiError(404, "segment_not_found")
    path = s.store.path(s.id, track, name)
    if not path.is_file():
        raise ApiError(404, "segment_not_found", "Segment nicht (mehr) im Puffer")
    ext = name.rsplit(".", 1)[-1].lower()
    return FileResponse(path, media_type=_TYPES.get(ext, "application/octet-stream"),
                        headers={"Cache-Control": "public, max-age=3600"})
