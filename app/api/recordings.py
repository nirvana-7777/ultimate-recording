from fastapi import APIRouter, Request, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel

from ..errors import ApiError

router = APIRouter(prefix="/api/v1/recordings")


class CreateTimer(BaseModel):
    provider: str
    channel_id: str
    start: int                         # Epoch-Sekunden Sendungsbeginn
    end: int                           # Epoch-Sekunden Sendungsende
    epg_id: str | None = None          # bei simpli: Programm-Codename (für Catchup)
    epg_event_id: str | None = None
    ultimate_epg_id: str | None = None
    title: str | None = None
    country: str | None = None
    mode: str = "auto"                 # auto | catchup | live
    padding_start: int | None = None   # Sekunden, nur live; None = Standard
    padding_end: int | None = None
    catchup_enabled: bool | None = None  # False, wenn die EPG die Sendung nicht für Catchup freigibt
    catchup_window_s: int | None = None  # Catchup-Fenster des Kanals in Sekunden (catchup_hours * 3600); None = Standard
    thumbnail: str | None = None       # optional: Bild-URL (http/https) der Sendung, wird nur gespeichert und ausgeliefert


async def create_from(body: CreateTimer, request: Request, response: Response) -> dict:
    mgr = request.app.state.recordings
    thumbnail = (body.thumbnail or "").strip() or None
    if thumbnail and (len(thumbnail) > 2048 or not thumbnail.lower().startswith(("http://", "https://"))):
        raise ApiError(422, "invalid_thumbnail", "thumbnail muss eine http(s)-URL (max. 2048 Zeichen) sein")
    row, created = await mgr.create(
        body.provider, body.channel_id, body.start, body.end, country=body.country, epg_id=body.epg_id,
        epg_event_id=body.epg_event_id, ultimate_epg_id=body.ultimate_epg_id, title=body.title, mode=body.mode,
        padding_start=body.padding_start, padding_end=body.padding_end, catchup_enabled=body.catchup_enabled,
        catchup_window_s=body.catchup_window_s, thumbnail=thumbnail)
    response.status_code = 201 if created else 200
    return mgr.view(row)


@router.post("")
async def create(body: CreateTimer, request: Request, response: Response):
    return await create_from(body, request, response)


@router.get("")
async def list_recordings(request: Request, status: str | None = None):
    mgr = request.app.state.recordings
    return [mgr.view(r) for r in mgr.list(status)]


@router.get("/{rid}")
async def get_recording(rid: str, request: Request):
    mgr = request.app.state.recordings
    return mgr.view(mgr.get(rid))


@router.delete("/{rid}", status_code=204)
async def delete_recording(rid: str, request: Request):
    await request.app.state.recordings.delete(rid)
    return Response(status_code=204)


@router.get("/{rid}/index.m3u8")
async def index(rid: str, request: Request):
    """HLS-Playlist mit Byte-Ranges über file.ts: Seek und Wiedergabe im Browser (Shaka/hls.js)."""
    text = await request.app.state.recordings.index_playlist(rid)
    return Response(text, media_type="application/vnd.apple.mpegurl", headers={"Cache-Control": "no-cache"})


@router.get("/{rid}/file.ts")
async def file(rid: str, request: Request):
    row = request.app.state.recordings.get(rid)
    if row["status"] != "done" or not row["path"]:
        raise ApiError(409, "recording_not_ready", f"Status ist {row['status']}")
    return FileResponse(row["path"], media_type="video/mp2t")
