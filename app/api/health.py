import os
import shutil

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, PlainTextResponse

from .. import metrics

router = APIRouter()
VERSION = "0.1.0"


def _vol(path) -> dict:
    p = str(path)
    ok = os.path.isdir(p) and os.access(p, os.W_OK)
    return {"path": p, "writable": ok, "free_bytes": shutil.disk_usage(p).free if os.path.isdir(p) else None}


@router.get("/health")
async def health(request: Request):
    st = request.app.state.settings
    vols = {"timeshift": _vol(st.timeshift_dir), "recordings": _vol(st.recordings_dir), "config": _vol(st.config_dir)}
    ok = all(v["writable"] for v in vols.values())
    body = {"status": "ok" if ok else "error", "version": VERSION, "volumes": vols,
            "sessions": len(request.app.state.manager.sessions)}
    return JSONResponse(body, status_code=200 if ok else 503)


@router.get("/metrics")
async def prometheus(request: Request):
    return PlainTextResponse(metrics.render(request.app), media_type="text/plain; version=0.0.4")
