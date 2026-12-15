"""Timer = geplante oder laufende Aufnahme. Dieselben Datensätze wie /recordings, nur die aktiven."""
from fastapi import APIRouter, Request, Response

from .recordings import CreateTimer, create_from

router = APIRouter(prefix="/api/v1/timers")


@router.get("/plan")
async def plan(request: Request, provider: str, channel_id: str, start: int, end: int, mode: str = "auto",
               country: str | None = None, padding_start: int | None = None, padding_end: int | None = None,
               catchup_enabled: bool | None = None, catchup_window_s: int | None = None):
    """Was würde ein Timer mit diesen Angaben tun? Zeigt Modus, Grund und Zeiten, ohne etwas anzulegen."""
    p = await request.app.state.recordings.plan(
        provider, channel_id, start, end, country=country, mode=mode, padding_start=padding_start,
        padding_end=padding_end, catchup_enabled=catchup_enabled,
        catchup_window_s=catchup_window_s)
    return {"mode": p.mode, "requested_mode": p.requested, "reason": p.reason, "ready_at": p.ready_at,
            "deadline": p.deadline, "window_s": p.window_s, "padding_start": p.padding_start,
            "padding_end": p.padding_end}


@router.post("")
async def create(body: CreateTimer, request: Request, response: Response):
    return await create_from(body, request, response)


@router.get("")
async def list_timers(request: Request):
    mgr = request.app.state.recordings
    return [mgr.view(r) for r in mgr.list_active()]


@router.get("/{rid}")
async def get_timer(rid: str, request: Request):
    mgr = request.app.state.recordings
    return mgr.view(mgr.get(rid))


@router.post("/{rid}/stop", status_code=202)
async def stop(rid: str, request: Request):
    """Laufende Live-Aufnahme jetzt beenden. Das bis dahin Aufgenommene bleibt erhalten."""
    mgr = request.app.state.recordings
    return mgr.view(await mgr.stop(rid))


@router.delete("/{rid}", status_code=204)
async def delete_timer(rid: str, request: Request):
    """Timer abbrechen. Bricht eine laufende Aufnahme ab und löscht Teildateien."""
    await request.app.state.recordings.delete(rid)
    return Response(status_code=204)
