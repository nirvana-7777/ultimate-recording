import asyncio
import json
import re
import time
from pathlib import Path

import aiohttp

from app.backend_client import BackendClient
from app.recording.manager import RecordingManager, valid_ts
from app.recording.naming import recording_path, slug
from tests.conftest import wait_until
from tests.fakes import ts_packets

TERMINAL = ("done", "failed")


def event(minutes_ago=20, length_min=10):
    now = int(time.time())
    return now - minutes_ago * 60, now - (minutes_ago - length_min) * 60


async def post(env, channel="c1", start=None, end=None, **extra):
    if start is None:
        start, end = event()
    body = {"provider": "p", "channel_id": channel, "start": start, "end": end,
            "epg_id": "prog-123", "title": "Tatort: Münster", **extra}
    return await env.client.post("/api/v1/recordings", json=body)


async def finished(env, rid, timeout=8):
    async def cond():
        r = (await env.client.get(f"/api/v1/recordings/{rid}")).json()
        return r if r["status"] in TERMINAL else None
    return await wait_until(cond, timeout=timeout)


def files(env):
    return sorted(p for p in env.dirs["recordings"].rglob("*") if p.is_file())


async def test_catchup_recording_is_downloaded_through_converter(env):
    env.origin.add_hls("c1")
    r = await post(env)
    assert r.status_code == 201, r.text
    rid = r.json()["id"]
    assert r.json()["status"] == "waiting_catchup"
    done = await finished(env, rid)
    assert done["status"] == "done", done
    assert done["size"] == 800 * 188
    assert re.fullmatch(r"p/c1/\d{4}-\d\d-\d\d_\d{4}_Tatort-Munster\.ts", done["path"])

    final = env.dirs["recordings"] / done["path"]
    assert final.read_bytes() == ts_packets(800)                   # Bytes unverändert vom Converter
    assert not list(final.parent.glob("*.part"))
    meta = json.loads(final.with_suffix(".json").read_text())
    assert (meta["id"], meta["epg_id"], meta["size"]) == (rid, "prog-123", 800 * 188)

    call = env.converter.calls[-1]                                  # Bearer + Catchup-Parameter am Converter
    assert call["auth"] == "Bearer conv"
    assert call["query"]["epg_id"] == "prog-123"
    start, end = event()
    assert abs(int(call["query"]["start_time"]) - start) <= 2 and abs(int(call["query"]["end_time"]) - end) <= 2

    lst = (await env.client.get("/api/v1/recordings", params={"status": "done"})).json()
    assert [x["id"] for x in lst] == [rid]
    f = await env.client.get(f"/api/v1/recordings/{rid}/file.ts", headers={"Range": "bytes=0-187"})
    assert f.status_code == 206 and f.content == ts_packets(1)


async def test_waits_until_catchup_is_available(env):
    env.origin.add_hls("c1")
    env.converter.behaviors = ["404", "404", "404"]
    rid = (await post(env)).json()["id"]
    done = await finished(env, rid)
    assert done["status"] == "done"
    assert done["attempts"] == 4                                   # drei Versuche ohne Catchup, dann Erfolg


async def test_truncated_download_is_retried_and_cleaned(env):
    env.origin.add_hls("c1")
    env.converter.behaviors = ["truncate", "garbage", "ok"]
    rid = (await post(env)).json()["id"]
    done = await finished(env, rid)
    assert (done["status"], done["attempts"]) == ("done", 3)
    assert [p.suffix for p in files(env)] == [".json", ".ts"]


async def test_gives_up_after_repeated_truncation(env):
    env.origin.add_hls("c1")
    env.converter.behaviors = ["truncate"] * 5
    rid = (await post(env)).json()["id"]
    done = await finished(env, rid)
    assert done["status"] == "failed"
    assert done["reason"].startswith("download_interrupted")
    assert done["attempts"] == 3
    assert files(env) == []                                        # nichts Halbes bleibt liegen


async def test_drm_at_converter_fails_immediately(env):
    env.origin.add_hls("c1")
    env.converter.behaviors = ["drm"]
    rid = (await post(env)).json()["id"]
    done = await finished(env, rid)
    assert (done["status"], done["attempts"]) == ("failed", 1)
    assert done["reason"].startswith("drm_not_supported")


async def test_wrong_converter_token_fails_permanently(env):
    env.origin.add_hls("c1")
    env.settings.converter_token = "wrong"
    rid = (await post(env)).json()["id"]
    done = await finished(env, rid)
    assert done["status"] == "failed" and done["reason"].startswith("converter_auth")
    assert len(env.converter.calls) == 1


async def test_deadline_ends_the_waiting(env):
    env.origin.add_hls("c1")
    now = int(time.time())
    env.backend.timeshift["c1"] = 3003                             # Frist = start + 3003 = in ~3 s
    env.converter.default = "404"
    rid = (await post(env, start=now - 3000, end=now - 2990)).json()["id"]
    done = await finished(env, rid, timeout=10)
    assert done["status"] == "failed"
    assert done["reason"].startswith("catchup_unavailable") and "404" in done["reason"]


async def test_create_validation(env):
    env.origin.add_hls("c1")
    env.origin.add_hls("wv")
    env.backend.drm["wv"] = {"com.widevine.alpha": {}}
    start, end = event()
    assert (await post(env, start=end, end=start)).status_code == 422
    r = await post(env, mode="live")                                 # Sendung ist vorbei
    assert (r.status_code, r.json()["error"]["code"]) == (409, "event_over")
    r = await post(env, channel="wv")
    assert (r.status_code, r.json()["error"]["code"]) == (409, "drm_not_supported")
    r = await post(env, channel="missing")
    assert (r.status_code, r.json()["error"]["code"]) == (404, "channel_not_found")
    now = int(time.time())
    r = await post(env, start=now - 3 * 3600, end=now - 3 * 3600 + 1800)         # Fenster 2 h
    assert (r.status_code, r.json()["error"]["code"]) == (409, "catchup_window_expired")
    r = await post(env, start=now - 3600, end=now - 3600 + 7260, mode="catchup")  # länger als das 2-h-Fenster
    assert (r.status_code, r.json()["error"]["code"]) == (409, "catchup_not_possible")
    env.backend.converter_base = None
    r = await post(env)
    assert (r.status_code, r.json()["error"]["code"]) == (409, "converter_not_configured")
    assert files(env) == [] and (await env.client.get("/api/v1/recordings")).json() == []


async def test_create_is_idempotent(env):
    env.origin.add_hls("c1")
    a = await post(env)
    b = await post(env)
    assert (a.status_code, b.status_code) == (201, 200)
    assert a.json()["id"] == b.json()["id"]
    await finished(env, a.json()["id"])


async def test_delete_cancels_running_download_and_removes_files(env):
    env.origin.add_hls("c1")
    env.converter.default = "slow"
    env.converter.packets = 4000                                   # ~ 8 s
    rid = (await post(env)).json()["id"]
    await wait_until(lambda: any(p.name.endswith(".part") for p in files(env)))
    assert (await env.client.delete(f"/api/v1/recordings/{rid}")).status_code == 204
    assert (await env.client.get(f"/api/v1/recordings/{rid}")).status_code == 404
    assert files(env) == []


async def test_delete_finished_recording_removes_ts_and_sidecar(env):
    env.origin.add_hls("c1")
    rid = (await post(env)).json()["id"]
    await finished(env, rid)
    assert len(files(env)) == 2
    assert (await env.client.delete(f"/api/v1/recordings/{rid}")).status_code == 204
    assert files(env) == []


async def test_file_not_ready_yet(env):
    env.origin.add_hls("c1")
    env.converter.default = "404"
    rid = (await post(env)).json()["id"]
    r = await env.client.get(f"/api/v1/recordings/{rid}/file.ts")
    assert (r.status_code, r.json()["error"]["code"]) == (409, "recording_not_ready")


async def test_parallel_downloads_are_limited(env):
    env.origin.add_hls("c1")
    env.converter.default = "slow"
    env.converter.packets = 300
    env.app.state.recordings._slots = asyncio.Semaphore(1)
    ids = []
    for i in range(3):
        start, end = event(20 + i)
        ids.append((await post(env, start=start, end=end)).json()["id"])
    for rid in ids:
        assert (await finished(env, rid, timeout=15))["status"] == "done"
    assert env.converter.max_active == 1


async def test_unfinished_jobs_resume_after_restart(env):
    env.origin.add_hls("c1")
    mgr_old = env.app.state.recordings
    start, end = event()
    part = env.dirs["recordings"] / "p" / "c1" / "old.ts.part"
    part.parent.mkdir(parents=True)
    part.write_bytes(b"halber download")
    mgr_old.db.insert({"id": "restart01", "provider": "p", "channel_id": "c1", "title": "Neustart",
                       "start_ts": start, "end_ts": end, "status": "downloading", "window_s": 7200,
                       "path": str(part)[:-5], "attempts": 1})
    async with aiohttp.ClientSession() as http:
        mgr = RecordingManager(env.settings, BackendClient(env.settings.backend_url, http), http, mgr_old.db)
        await mgr.start()
        assert not part.exists()                                    # halber Download verworfen
        row = await wait_until(lambda: (r := mgr.db.get("restart01"))["status"] == "done" and r)
        assert row["attempts"] == 2
        await mgr.shutdown()
    assert (Path(row["path"])).read_bytes() == ts_packets(800)


def test_valid_ts_and_naming(tmp_path):
    ok = tmp_path / "ok.ts"
    ok.write_bytes(ts_packets(3))
    assert valid_ts(ok)
    cut = tmp_path / "cut.ts"
    cut.write_bytes(ts_packets(3)[:-10])
    assert not valid_ts(cut)
    bad = tmp_path / "bad.ts"
    bad.write_bytes(b"\x00" * 188)
    assert not valid_ts(bad)
    assert not valid_ts(tmp_path / "empty.ts") if (tmp_path / "empty.ts").write_bytes(b"") is not None else True

    assert slug("Tatort: Münster – Folge 1/2") == "Tatort-Munster-Folge-1-2"
    assert slug("***") == "Aufnahme"
    p = recording_path(tmp_path, "simpli", "ORF 1/HD", "Zeit im Bild", 1_800_000_000, "abcd1234")
    assert p.parent == tmp_path / "simpli" / "ORF-1-HD"
    assert re.fullmatch(r"\d{4}-\d\d-\d\d_\d{4}_Zeit-im-Bild\.ts", p.name)
    p.parent.mkdir(parents=True)
    p.write_bytes(b"x")
    assert recording_path(tmp_path, "simpli", "ORF 1/HD", "Zeit im Bild", 1_800_000_000, "abcd1234").name.endswith("_abcd.ts")


async def test_missing_recordings_dir_is_created(env):
    env.origin.add_hls("c1")
    env.dirs["recordings"].rmdir()                                  # Volume noch nicht angelegt
    rid = (await post(env)).json()["id"]
    assert (await finished(env, rid))["status"] == "done"
