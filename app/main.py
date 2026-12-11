import logging
from contextlib import asynccontextmanager

import aiohttp
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from .api import health, playback, recordings, sessions, timers
from .backend_client import BackendClient
from .config import Settings
from .errors import register_error_handlers
from .recording.db import RecordingDb
from .recording.manager import RecordingManager
from .timeshift.fetch import Fetcher
from .timeshift.manager import SessionManager
from .timeshift.store import Store

log = logging.getLogger("ur")


def create_app(settings: Settings | None = None, clock=None) -> FastAPI:
    settings = settings or Settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        logging.basicConfig(level=settings.log_level.upper(),
                            format="%(asctime)s %(levelname)s %(name)s: %(message)s")
        store = Store(settings.timeshift_dir)
        store.wipe()                      # schlägt laut fehl, wenn /timeshift nicht schreibbar ist
        settings.recordings_dir.mkdir(parents=True, exist_ok=True)
        settings.config_dir.mkdir(parents=True, exist_ok=True)
        async with aiohttp.ClientSession() as http:
            backend = BackendClient(settings.backend_url, http)
            fetcher = Fetcher(http, settings.max_parallel_downloads)
            kwargs = {"clock": clock} if clock else {}
            manager = SessionManager(settings, store, fetcher, backend, **kwargs)
            manager.start_janitor()
            app.state.manager = manager
            app.state.store = store
            db = RecordingDb(settings.config_dir / "state.db")
            rec_kwargs = {"clock": clock} if clock else {}
            rec = RecordingManager(settings, backend, http, db, **rec_kwargs)
            await rec.start()
            app.state.recordings = rec
            log.info("ultimate-recording bereit (timeshift=%s)", settings.timeshift_dir)
            try:
                yield
            finally:
                await rec.shutdown()
                await manager.shutdown()
                db.close()

    app = FastAPI(title="ultimate-recording", version=health.VERSION, lifespan=lifespan)
    app.state.settings = settings
    register_error_handlers(app)
    if settings.cors_list:
        app.add_middleware(CORSMiddleware, allow_origins=settings.cors_list,
                           allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
                           allow_headers=["Range", "Content-Type"],
                           expose_headers=["Content-Length", "Content-Range", "Accept-Ranges"])
    app.include_router(health.router)
    app.include_router(sessions.router)
    app.include_router(playback.router)
    app.include_router(recordings.router)
    app.include_router(timers.router)
    return app


app = create_app()
