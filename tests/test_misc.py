import base64
import json

import pytest

from app.backend_client import decode_drm_header
from app.config import Settings, parse_size
from app.timeshift.session import redact


def test_parse_size():
    assert parse_size("40GB") == 40 * 1024**3
    assert parse_size("512 MB") == 512 * 1024**2
    assert parse_size("1024") == 1024
    assert parse_size(7) == 7
    with pytest.raises(ValueError):
        parse_size("viel")


def test_settings_from_env(monkeypatch):
    monkeypatch.setenv("UR_TIMESHIFT_MAX_BYTES", "2GB")
    monkeypatch.setenv("UR_CORS_ORIGINS", "http://a, http://b")
    s = Settings()
    assert s.timeshift_max_bytes == 2 * 1024**3
    assert s.cors_list == ["http://a", "http://b"]


def test_decode_drm_header():
    enc = base64.b64encode(json.dumps({"none": {}}).encode()).decode()
    assert decode_drm_header(enc) == {"none"}
    enc = base64.b64encode(json.dumps({"com.widevine.alpha": {}, "org.w3.clearkey": {}}).encode()).decode()
    assert decode_drm_header(enc) == {"com.widevine.alpha", "org.w3.clearkey"}
    assert decode_drm_header(None) is None
    assert decode_drm_header("###") is None
    assert decode_drm_header(base64.b64encode(b"[1]").decode()) is None


def test_redact():
    assert "abc123" not in redact("http://x/y.m3u8?hdnts=abc123&a=1")
    assert "a=1" in redact("http://x/y.m3u8?hdnts=abc123&a=1")


async def test_health_and_startup_wipe(env):
    assert not (env.dirs["timeshift"] / "stale").exists()          # Rest der alten Laufzeit ist weg
    r = await env.client.get("/health")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok"
    assert all(v["writable"] for v in body["volumes"].values())


async def test_cors_headers(env):
    r = await env.client.options("/api/v1/sessions", headers={
        "Origin": "http://ui", "Access-Control-Request-Method": "POST"})
    assert r.headers.get("access-control-allow-origin") in ("*", "http://ui")
    r = await env.client.get("/health", headers={"Origin": "http://ui"})
    assert r.headers.get("access-control-allow-origin") in ("*", "http://ui")


async def test_range_request_on_segment(env):
    env.origin.add_hls("c1")
    r = await env.client.post("/api/v1/sessions", json={"provider": "p", "channel_id": "c1"})
    sid = r.json()["session_id"]
    r = await env.client.get(f"/api/v1/sessions/{sid}/t/v0/0.ts", headers={"Range": "bytes=0-9"})
    assert r.status_code == 206
    assert len(r.content) == 10
