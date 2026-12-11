import asyncio

import httpx
import pytest_asyncio

from app.config import Settings
from app.main import create_app
from tests.fakes import FakeBackend, FakeConverter, FakeOrigin, start


async def wait_until(cond, timeout=6.0, interval=0.05):
    end = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < end:
        r = cond() if not asyncio.iscoroutinefunction(cond) else await cond()
        if asyncio.iscoroutine(r):
            r = await r
        if r:
            return r
        await asyncio.sleep(interval)
    raise AssertionError("Bedingung nicht rechtzeitig erfüllt")


class Env:
    pass


@pytest_asyncio.fixture
async def env(tmp_path):
    e = Env()
    e.origin = FakeOrigin()
    e.backend = FakeBackend(e.origin)
    e.origin_runner, e.origin.base = await start(e.origin.app())
    e.backend_runner, backend_url = await start(e.backend.app())
    e.converter = FakeConverter()
    e.converter_runner, conv_url = await start(e.converter.app())
    e.backend.converter_base = conv_url
    e.dirs = {k: tmp_path / k for k in ("timeshift", "recordings", "config")}
    for d in e.dirs.values():
        d.mkdir()
    (e.dirs["timeshift"] / "stale").mkdir()                    # Rest einer alten Laufzeit
    (e.dirs["timeshift"] / "stale" / "x.ts").write_bytes(b"old")
    e.settings = Settings(
        backend_url=backend_url, public_url="http://test",
        timeshift_dir=e.dirs["timeshift"], recordings_dir=e.dirs["recordings"], config_dir=e.dirs["config"],
        poll_interval_override_s=0.05, janitor_interval_s=0.1, ready_timeout_s=3,
        timeshift_grace_s=1, viewer_timeout_s=1, timeshift_default_window_s=3600,
        timeshift_max_sessions=3, origin_dead_s=30, cors_origins="*",
        converter_token="conv", catchup_delay_s=0, catchup_poll_s=0.1, catchup_safety_s=0,
        catchup_window_s=7200, max_parallel_recordings=2, min_free_bytes=1,
        padding_start_s=0, padding_end_s=0, live_reconnect_s=0.1, live_giveup_s=60)
    e.app = create_app(e.settings)
    async with e.app.router.lifespan_context(e.app):
        e.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=e.app), base_url="http://test")
        yield e
        await e.client.aclose()
    await e.origin_runner.cleanup()
    await e.backend_runner.cleanup()
    await e.converter_runner.cleanup()


async def create(env, channel, **extra):
    r = await env.client.post("/api/v1/sessions", json={"provider": "p", "channel_id": channel, **extra})
    return r
