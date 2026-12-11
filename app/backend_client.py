"""Client für den Ultimate Backend (Control Plane)."""
import base64
import json
from dataclasses import dataclass
from urllib.parse import quote

import aiohttp

from .errors import ApiError


@dataclass
class ManifestInfo:
    stream_format: str | None          # "hls" | "dash" | None
    drm_schemes: set[str] | None       # None = unbekannt (Header fehlte/kaputt)
    timeshift_seconds: int = 0
    ts_stream_url: str | None = None
    ts_catchup_template: str | None = None   # enthält {start_time} und {end_time}


@dataclass
class OriginInfo:
    manifest_url: str
    manifest_headers: dict
    segment_headers: dict


def decode_drm_header(value: str | None) -> set[str] | None:
    if not value:
        return None
    try:
        data = json.loads(base64.b64decode(value))
        return set(data.keys()) if isinstance(data, dict) else None
    except Exception:
        return None


class BackendClient:
    def __init__(self, base_url: str, http: aiohttp.ClientSession):
        self.base = base_url.rstrip("/")
        self.http = http

    def _url(self, provider: str, channel_id: str, tail: str) -> str:
        return (f"{self.base}/api/providers/{quote(provider, safe='')}"
                f"/channels/{quote(str(channel_id), safe='')}/{tail}")

    async def _get(self, url: str, country: str | None):
        params = {"country": country} if country else None
        try:
            async with self.http.get(url, params=params,
                                     timeout=aiohttp.ClientTimeout(total=20)) as r:
                if r.status == 404:
                    raise ApiError(404, "channel_not_found", "Kanal beim Backend unbekannt")
                if r.status >= 400:
                    raise ApiError(502, "backend_error", f"Backend antwortete mit {r.status}")
                return dict(r.headers), await r.json(content_type=None)
        except (aiohttp.ClientError, TimeoutError) as e:
            raise ApiError(502, "backend_unavailable", str(e)) from e

    async def manifest(self, provider: str, channel_id: str, country: str | None = None) -> ManifestInfo:
        headers, body = await self._get(self._url(provider, channel_id, "manifest"), country)
        low = {k.lower(): v for k, v in headers.items()}
        fmt = (body or {}).get("stream_format") or low.get("x-kodi-stream-format")
        body = body or {}
        return ManifestInfo(
            stream_format=fmt.lower() if isinstance(fmt, str) else None,
            drm_schemes=decode_drm_header(low.get("x-kodi-drm-configs")),
            timeshift_seconds=int(body.get("timeshift_seconds") or 0),
            ts_stream_url=body.get("ts_stream_url"),
            ts_catchup_template=body.get("ts_catchup_stream_url_template"),
        )

    async def origin(self, provider: str, channel_id: str, country: str | None = None) -> OriginInfo:
        _, body = await self._get(self._url(provider, channel_id, "manifest/url"), country)
        if not body or not body.get("manifest_url"):
            raise ApiError(502, "origin_unavailable", "Backend lieferte keine manifest_url")
        return OriginInfo(
            manifest_url=body["manifest_url"],
            manifest_headers=body.get("manifest_headers") or {},
            segment_headers=body.get("segment_headers") or {},
        )
