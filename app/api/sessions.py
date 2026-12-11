from datetime import datetime, timezone

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel

router = APIRouter(prefix="/api/v1")


class CreateSession(BaseModel):
    provider: str
    channel_id: str
    country: str | None = None
    paused_at: float | None = None     # Epoch der Pausenstelle
    window_s: int | None = None
    client_id: str | None = None


class Heartbeat(BaseModel):
    client_id: str


def _iso(epoch: float | None) -> str | None:
    return None if epoch is None else datetime.fromtimestamp(epoch, timezone.utc).isoformat()


@router.post("/sessions")
async def create_session(body: CreateSession, request: Request, response: Response):
    mgr = request.app.state.manager
    s, client_id, created = await mgr.create(body.provider, body.channel_id, body.country,
                                             body.window_s, body.client_id)
    response.status_code = 201 if created else 200
    path = "master.m3u8" if s.fmt == "hls" else "manifest.mpd"
    start, _ = s.mirror.buffer_range()
    resume = None
    if start is not None:
        resume = max(body.paused_at, start) if body.paused_at else start
    return {
        "session_id": s.id,
        "client_id": client_id,
        "format": s.fmt,
        "manifest_url": f"{request.app.state.settings.public_url.rstrip('/')}/api/v1/sessions/{s.id}/{path}",
        "buffer_start": _iso(start),
        "buffer_start_epoch": start,
        "resume_epoch": resume,
        "window_s": s.window_s,
        "tracks": s.mirror.tracks_info(),
    }


@router.get("/sessions/{sid}")
async def get_session(sid: str, request: Request):
    return request.app.state.manager.get(sid).info()


@router.put("/sessions/{sid}/heartbeat")
async def heartbeat(sid: str, body: Heartbeat, request: Request):
    s = request.app.state.manager.get(sid)
    s.touch(body.client_id)
    return {"state": s.state, "viewers": len(s.viewers)}


@router.delete("/sessions/{sid}", status_code=204)
async def leave(sid: str, request: Request, client_id: str | None = None):
    s = request.app.state.manager.get(sid)
    if client_id:
        s.drop_viewer(client_id)
    else:
        s.viewers.clear()
        s._check_empty()
    return Response(status_code=204)
