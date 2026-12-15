import asyncio
import json
import time
from pathlib import Path

import aiohttp

from app.backend_client import BackendClient
from app.recording.manager import RecordingManager, valid_ts
from tests.conftest import wait_until
from tests.fakes import ts_packets


def t0():
    return int(time.time())


async def make(env, start, end, channel="c1", **extra):
    body = {"provider": "p", "channel_id": channel, "start": start, "end": end, "title": "Live Test", "catchup_window_s": 7200, **extra}
    return await env.client.post("/api/v1/timers", json=body)


async def plan(env, **q):
    return await env.client.get("/api/v1/timers/plan", params={"provider": "p", "channel_id": "c1", "catchup_window_s": 7200, **q})


async def status(env, rid):
    return (await env.client.get(f"/api/v1/timers/{rid}")).json()


async def wait_status(env, rid, *wanted, timeout=10):
    async def cond():
        r = await status(env, rid)
        return r if r["status"] in wanted else None
    return await wait_until(cond, timeout=timeout)


def rec_files(env):
    return sorted(p for p in env.dirs["recordings"].rglob("*") if p.is_file())


def packets_in(path: Path) -> int:
    return path.stat().st_size // 188


async def test_plan_resolves_auto_mode(env):
    env.origin.add_hls("c1")
    n = t0()
    r = (await plan(env, start=n - 1200, end=n - 600)).json()
    assert r["mode"] == "catchup" and r["reason"].startswith("Catchup")
    r = (await plan(env, start=n - 60, end=n + 300)).json()
    assert r["mode"] == "catchup" and r["ready_at"] == n + 300
    r = (await plan(env, start=n + 600, end=n + 600 + 3 * 3600, padding_start=30, padding_end=90)).json()
    assert r["mode"] == "live" and "Fenster" in r["reason"]            # 3-h-Sendung, 2-h-Fenster
    assert (r["padding_start"], r["padding_end"]) == (30, 90)
    assert r["ready_at"] == n + 600 - 30 and r["deadline"] == n + 600 + 3 * 3600 + 90
    r = (await plan(env, start=n + 600, end=n + 1200, catchup_enabled="false")).json()
    assert r["mode"] == "live" and "freigegeben" in r["reason"]
    r = await plan(env, start=n - 1200, end=n - 600, mode="live")
    assert (r.status_code, r.json()["error"]["code"]) == (409, "event_over")
    r = await plan(env, start=n + 600, end=n + 600 + 3 * 3600, mode="catchup")
    assert (r.status_code, r.json()["error"]["code"]) == (409, "catchup_not_possible")
    env.backend.converter_base = None
    r = await plan(env, start=n + 600, end=n + 1200)
    assert (r.status_code, r.json()["error"]["code"]) == (409, "converter_not_configured")
    assert (await env.client.get("/api/v1/timers")).json() == []         # plan legt nichts an


async def test_live_capture_with_valid_ts_and_sidecar(env):
    env.origin.add_hls("c1")
    n = t0()
    r = await make(env, n + 1, n + 3, mode="live")
    assert r.status_code == 201, r.text
    rid = r.json()["id"]
    assert (r.json()["mode"], r.json()["status"]) == ("live", "scheduled")
    await wait_status(env, rid, "recording")
    assert [x["id"] for x in (await env.client.get("/api/v1/timers")).json()] == [rid]
    done = await wait_status(env, rid, "done", "failed")
    assert done["status"] == "done", done
    assert [x["id"] for x in (await env.client.get("/api/v1/timers")).json()] == []     # nicht mehr aktiv

    final = env.dirs["recordings"] / done["path"]
    assert valid_ts(final)
    assert 100 <= packets_in(final) <= 400                             # ~2 s bei 100 Paketen/s
    call = env.converter.calls[0]
    assert call["auth"] == "Bearer conv" and "start_time" not in call["query"]
    meta = json.loads(final.with_suffix(".json").read_text())
    assert (meta["mode"], meta["parts"]) == ("live", 1)
    assert [p.name for p in rec_files(env) if ".part" in p.name] == []


async def test_padding_extends_capture_window(env):
    env.origin.add_hls("c1")
    n = t0()
    r = await make(env, n + 3, n + 4, mode="live", padding_start=2, padding_end=1)     # Aufnahme n+1 .. n+5
    rid = r.json()["id"]
    done = await wait_status(env, rid, "done", "failed", timeout=12)
    assert done["status"] == "done"
    meta = json.loads((env.dirs["recordings"] / done["path"]).with_suffix(".json").read_text())
    assert meta["captured_from"] < n + 3 - 1                           # vor dem Sendungsbeginn gestartet
    assert meta["captured_to"] >= n + 5 - 0.3                          # erst nach Ende + Nachlauf beendet
    assert (meta["padding_start"], meta["padding_end"]) == (2, 1)


async def test_reconnect_after_stream_drop_concatenates_parts(env):
    env.origin.add_hls("c1")
    env.converter.behaviors = ["live_cut", "live"]
    n = t0()
    rid = (await make(env, n - 5, n + 3, mode="live")).json()["id"]
    done = await wait_status(env, rid, "done", "failed")
    assert done["status"] == "done", done
    assert done["parts"] == 2 and len(done["gaps"]) == 1
    assert done["reason"] == "1 Unterbrechung(en)"
    final = env.dirs["recordings"] / done["path"]
    assert valid_ts(final) and packets_in(final) >= 100
    data = final.read_bytes()
    assert data[:188 * 30] == ts_packets(30)                            # erster Teil unverändert, danach der zweite
    assert data[188 * 30:188 * 31] == ts_packets(1)


async def test_gives_up_without_data(env):
    env.origin.add_hls("c1")
    env.converter.default = "404"
    env.settings.live_giveup_s = 1.0
    n = t0()
    rid = (await make(env, n - 1, n + 30, mode="live")).json()["id"]
    done = await wait_status(env, rid, "done", "failed", timeout=8)
    assert done["status"] == "failed" and done["reason"].startswith("stream_unavailable")
    assert rec_files(env) == []


async def test_stop_keeps_what_was_recorded(env):
    env.origin.add_hls("c1")
    env.converter.default = "live"
    n = t0()
    rid = (await make(env, n - 1, n + 120, mode="live")).json()["id"]
    await wait_status(env, rid, "recording")
    await asyncio.sleep(1.0)
    r = await env.client.post(f"/api/v1/timers/{rid}/stop")
    assert r.status_code == 202
    done = await wait_status(env, rid, "done", "failed", timeout=5)
    assert done["status"] == "done" and done["reason"] is None
    assert valid_ts(env.dirs["recordings"] / done["path"])
    assert (await env.client.post(f"/api/v1/timers/{rid}/stop")).status_code == 409   # nicht mehr aktiv


async def test_delete_aborts_running_capture(env):
    env.origin.add_hls("c1")
    n = t0()
    rid = (await make(env, n - 1, n + 120, mode="live")).json()["id"]
    await wait_status(env, rid, "recording")
    await asyncio.sleep(0.5)
    assert any(".part" in p.name for p in rec_files(env))
    assert (await env.client.delete(f"/api/v1/timers/{rid}")).status_code == 204
    assert (await env.client.get(f"/api/v1/timers/{rid}")).status_code == 404
    assert rec_files(env) == []


async def test_capture_conflicts(env):
    for c in ("c1", "c2", "c3"):
        env.origin.add_hls(c)
    env.settings.max_parallel_captures = 1
    n = t0() + 3600
    a = await make(env, n, n + 1800, channel="c1", mode="live", title="A")
    assert a.status_code == 201
    r = await make(env, n + 600, n + 2400, channel="c2", mode="live", title="B")                # anderer Sender, überlappt
    assert (r.status_code, r.json()["error"]["code"]) == (409, "capture_conflict")
    assert "A" in r.json()["error"]["message"]
    assert (await make(env, n + 600, n + 2400, channel="c1", mode="live", title="A2")).status_code == 201   # gleicher Sender
    assert (await make(env, n + 5000, n + 6000, channel="c2", mode="live", title="C")).status_code == 201    # später
    r = await make(env, n - 100, n + 10, channel="c3", mode="live", padding_end=300)                          # Nachlauf überlappt
    assert (r.status_code, r.json()["error"]["code"]) == (409, "capture_conflict")
    env.settings.max_parallel_captures = 2
    assert (await make(env, n + 600, n + 2400, channel="c2", mode="live", title="B")).status_code == 201
    for t in (await env.client.get("/api/v1/timers")).json():
        await env.client.delete(f"/api/v1/timers/{t['id']}")


async def test_auto_picks_catchup_and_waits_for_event_end(env):
    env.origin.add_hls("c1")
    n = t0()
    r = await make(env, n - 5, n + 2)                                     # auto, Sendung endet in 2 s
    assert (r.json()["mode"], r.json()["requested_mode"]) == ("catchup", "auto")
    rid = r.json()["id"]
    await asyncio.sleep(0.8)
    assert (await status(env, rid))["status"] == "waiting_catchup" and env.converter.calls == []   # noch nicht vorbei
    done = await wait_status(env, rid, "done", "failed")
    assert done["status"] == "done" and env.converter.calls[0]["query"].get("start_time")


async def test_auto_falls_back_to_live_when_catchup_not_enabled(env):
    env.origin.add_hls("c1")
    n = t0()
    r = await make(env, n - 1, n + 2, catchup_enabled=False)
    assert r.json()["mode"] == "live"
    done = await wait_status(env, r.json()["id"], "done", "failed")
    assert done["status"] == "done" and "start_time" not in env.converter.calls[0]["query"]


async def test_scheduled_and_unfinished_jobs_survive_restart(env):
    env.origin.add_hls("c1")
    mgr_old = env.app.state.recordings
    n = t0()
    part = env.dirs["recordings"] / "p" / "c1" / "old.ts.part0"
    part.parent.mkdir(parents=True)
    part.write_bytes(b"halbe aufnahme")
    base = {"provider": "p", "channel_id": "c1", "mode": "live", "window_s": 7200, "padding_start": 0, "padding_end": 0}
    mgr_old.db.insert({**base, "id": "sched01", "title": "geplant", "start_ts": n + 1, "end_ts": n + 3, "status": "scheduled"})
    mgr_old.db.insert({**base, "id": "run01", "title": "lief", "start_ts": n - 5, "end_ts": n + 3, "status": "recording",
                       "path": str(part)[:-6], "parts": 1})
    mgr_old.db.insert({**base, "id": "late01", "title": "verpasst", "start_ts": n - 100, "end_ts": n - 50, "status": "scheduled"})
    async with aiohttp.ClientSession() as http:
        mgr = RecordingManager(env.settings, BackendClient(env.settings.backend_url, http), http, mgr_old.db)
        await mgr.start()
        assert not part.exists()                                          # Teilaufnahme verworfen
        async def finished(rid):
            r = mgr.db.get(rid)
            return r if r["status"] in ("done", "failed") else None
        for rid in ("sched01", "run01", "late01"):
            await wait_until(lambda rid=rid: finished(rid), timeout=10)
        await mgr.shutdown()
    assert mgr.db.get("sched01")["status"] == "done" and mgr.db.get("run01")["status"] == "done"
    late = mgr.db.get("late01")
    assert late["status"] == "failed" and late["reason"].startswith("missed")
    assert valid_ts(Path(mgr.db.get("run01")["path"]))


async def test_thumbnail_is_stored_and_returned(env):
    env.origin.add_hls("c1")
    n = t0()
    r = await make(env, n + 3600, n + 5400, thumbnail="https://img.example/show.jpg")
    assert r.status_code == 201 and r.json()["thumbnail"] == "https://img.example/show.jpg"
    rid = r.json()["id"]
    assert (await status(env, rid))["thumbnail"] == "https://img.example/show.jpg"
    listed = (await env.client.get("/api/v1/recordings")).json()
    assert [x["thumbnail"] for x in listed] == ["https://img.example/show.jpg"]
    env.origin.add_hls("c2")
    r = await make(env, n + 7200, n + 9000, channel="c2")
    assert r.status_code == 201 and r.json()["thumbnail"] is None


async def test_thumbnail_must_be_http_url(env):
    env.origin.add_hls("c1")
    n = t0()
    for bad in ("javascript:alert(1)", "/local/path.jpg", "x" * 2100):
        r = await make(env, n + 3600, n + 5400, thumbnail=bad)
        assert (r.status_code, r.json()["error"]["code"]) == (422, "invalid_thumbnail")
    assert (await env.client.get("/api/v1/timers")).json() == []


async def test_plan_uses_channel_catchup_window_not_timeshift(env):
    env.origin.add_hls("c1")
    env.backend.timeshift["c1"] = 600                        # Live-DVR-Puffer: darf das Catchup-Fenster nicht bestimmen
    n = int(time.time())
    start, end = n - 5 * 3600, n - 4 * 3600                  # 5 h alt: ausserhalb des Standardfensters (2 h)
    assert (await plan(env, start=start, end=end, mode="catchup")).status_code == 409
    r = await plan(env, start=start, end=end, mode="catchup", catchup_window_s=24 * 3600)
    assert r.status_code == 200 and r.json()["window_s"] == 24 * 3600


async def test_no_catchup_window_means_no_catchup(env):
    env.origin.add_hls("c1")
    n = int(time.time())
    start, end = n + 600, n + 1200
    r = await plan(env, start=start, end=end, mode="catchup", catchup_window_s=0)
    assert r.status_code == 409 and r.json()["error"]["code"] == "catchup_not_available"
    r = await plan(env, start=start, end=end, catchup_window_s=0)          # auto: ohne Fenster live
    assert r.status_code == 200 and r.json()["mode"] == "live"
