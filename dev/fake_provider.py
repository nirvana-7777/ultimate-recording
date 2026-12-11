"""Fake-Provider für die lokale Entwicklung: Backend (:9001) + Origin (:9002) mit echtem Medienmaterial.

    ./dev/make_media.sh                  # einmalig, braucht ffmpeg
    python -m dev.fake_provider          # Kanäle 'hls' und 'dash', der Live-Rand läuft alle 2 s weiter
"""
import asyncio

from dev.fake_converter import make_app as converter_app
from dev.real_origin import RealOrigin
from tests.fakes import FakeBackend, start


async def main(backend_port=9001, origin_port=9002):
    origin = RealOrigin()
    backend = FakeBackend(origin)
    origin_runner, origin.base = await start(origin.app(), origin_port)
    conv_runner, conv_url = await start(converter_app(origin.base), 9003)
    backend.converter_base = conv_url
    backend_runner, backend_url = await start(backend.app(), backend_port)
    print(f"Fake-Backend: {backend_url}  (Provider beliebig, Kanäle: hls, dash)")
    print(f"Fake-Origin:  {origin.base}")
    print(f"Fake-Converter: {conv_url}  (Token 'dev', echter ffmpeg-Remux)")
    print(f"Start: UR_BACKEND_URL={backend_url} uvicorn app.main:app --port 8100")
    try:
        await origin.tick()
    finally:
        await origin_runner.cleanup()
        await backend_runner.cleanup()
        await conv_runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
