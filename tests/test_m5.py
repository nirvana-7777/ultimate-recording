import asyncio
import json
import os
import re
import time
from pathlib import Path

import aiohttp

from app.backend_client import BackendClient
from app.metrics import METRICS
from app.recording.manager import RecordingManager
from tests.conftest import wait_until
from tests.fakes import ts_packets
from tests.test_recordings import event, finished, post
from tests.test_timers import make, rec_files, t0, wait_status


def metric(text: str, name: str, labels: str = "") -> float:
    m = re.search(rf"^{re.escape(name + labels)} ([0-9.e+-]+)$", text, re.M)
    return float(m.group(1)) if m else 0.0


async def test_metrics_report_sessions_segments_and_recordings(env):
    env.origin.add_hls("c1")
    before = METRICS.snapshot()
    sid = (await env.client.post("/api/v1/sessions", json={"provider": "p", "channel_id": "c1"})).json()["session_id"]
    rid = (await post(env)).json()["id"]
    await finished(env, rid)
    r = await env.client.get("/metrics")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/plain")
    text = r.text
    assert "# TYPE ur_segments_mirrored_total counter" in text and "# TYPE ur_sessions_active gauge" in text
    assert metric(text, "ur_sessions_active") == 1
    assert metric(text, "ur_timeshift_bytes") > 0
    assert metric(text, "ur_segments_mirrored_total", '{fmt="hls"}') - before.get(("ur_segments_mirrored_total", (("fmt", "hls"),)), 0) >= 15
    assert metric(text, "ur_recordings", '{status="done"}') == 1
    assert metric(text, "ur_recordings_finished_total", '{mode="catchup",status="done"}') >= 1
    assert metric(text, "ur_recorded_bytes_total", '{mode="catchup"}') >= 800 * 188
    assert metric(text, "ur_disk_free_bytes", '{volume="recordings"}') > 0
    await env.client.delete(f"/api/v1/sessions/{sid}")


def row(env, rid, **kw):
    base = {"provider": "p", "channel_id": "c1", "mode": "catchup", "window_s": 7200, "padding_start": 0, "padding_end": 0,
            "title": "Alt", "start_ts": 100, "end_ts": 200, "status": "done"}
    env.app.state.recordings.db.insert({**base, "id": rid, **kw})


async def test_housekeeping_removes_old_entries_and_orphans(env):
    env.settings.failed_keep_days = 2
    env.settings.recordings_keep_days = 5
    mgr = env.app.state.recordings
    now = time.time()
    day = 86400
    rec = env.dirs["recordings"] / "p" / "c1"
    rec.mkdir(parents=True)
    old_done, new_done = rec / "old.ts", rec / "new.ts"
    for f in (old_done, new_done):
        f.write_bytes(ts_packets(2))
        f.with_suffix(".json").write_text("{}")
        f.with_suffix(".m3u8").write_text("#EXTM3U")
    row(env, "olddone", path=str(old_done)); mgr.db.update("olddone", finished=now - 6 * day)
    row(env, "newdone", path=str(new_done)); mgr.db.update("newdone", finished=now - 1 * day)
    row(env, "oldfail", status="failed"); mgr.db.update("oldfail", finished=now - 3 * day)
    row(env, "newfail", status="failed"); mgr.db.update("newfail", finished=now - 3600)
    # .part-Dateien: eine gehört zu einer laufenden Aufnahme, zwei sind verwaist (alt/frisch)
    active = rec / "run.ts"
    row(env, "run", status="recording", mode="live", path=str(active))
    keep = Path(str(active) + ".part0"); keep.write_bytes(ts_packets(1))
    orphan_old = rec / "ghost.ts.part"; orphan_old.write_bytes(b"x")
    os.utime(orphan_old, (now - 3600, now - 3600))
    orphan_new = rec / "fresh.ts.part0"; orphan_new.write_bytes(b"x")

    removed = await mgr.sweep()
    assert removed == {"failed": 1, "recordings": 1, "orphans": 1}
    assert mgr.db.get("olddone") is None and mgr.db.get("oldfail") is None
    assert mgr.db.get("newdone") and mgr.db.get("newfail") and mgr.db.get("run")
    assert not old_done.exists() and not old_done.with_suffix(".json").exists() and not old_done.with_suffix(".m3u8").exists()
    assert new_done.exists() and keep.exists() and orphan_new.exists() and not orphan_old.exists()
    await mgr.delete("run")


async def test_recordings_are_kept_forever_by_default(env):
    mgr = env.app.state.recordings
    row(env, "ancient"); mgr.db.update("ancient", finished=time.time() - 3650 * 86400)
    assert (await mgr.sweep())["recordings"] == 0 and mgr.db.get("ancient")


def new_manager(env, http, db):
    return RecordingManager(env.settings, BackendClient(env.settings.backend_url, http), http, db)


async def test_running_capture_resumes_after_restart_and_keeps_earlier_parts(env):
    env.origin.add_hls("c1")
    n = t0()
    old = env.app.state.recordings
    rid = (await make(env, n - 2, n + 5, mode="live")).json()["id"]
    await wait_status(env, rid, "recording")
    await wait_until(lambda: any(".part" in p.name and p.stat().st_size > 188 * 20 for p in rec_files(env)))
    await old.shutdown()                                           # Neustart des Dienstes: Task wird abgebrochen
    path = old.db.get(rid)["path"]
    first = sorted(Path(path).parent.glob(Path(path).name + ".part*"))
    assert first and old.db.get(rid)["status"] == "recording"       # Teilaufnahme bleibt liegen
    first_bytes = first[0].read_bytes()
    first_bytes = first_bytes[: len(first_bytes) // 188 * 188]
    async with aiohttp.ClientSession() as http:
        mgr = new_manager(env, http, old.db)
        await mgr.start()
        await wait_until(lambda: (r := mgr.db.get(rid))["status"] in ("done", "failed") and r, timeout=12)
        await mgr.shutdown()
    done = mgr.db.get(rid)
    assert done["status"] == "done", done
    assert done["parts"] >= 2 and done["gaps"] and len(json.loads(done["gaps"])) >= 1
    data = Path(done["path"]).read_bytes()
    assert data.startswith(first_bytes) and len(data) % 188 == 0       # Davor Aufgenommenes steht vorn
    assert [p.name for p in rec_files(env) if ".part" in p.name] == []


async def test_partial_recording_is_finalized_when_the_window_closed_during_downtime(env):
    mgr_old = env.app.state.recordings
    n = t0()
    rec = env.dirs["recordings"] / "p" / "c1"
    rec.mkdir(parents=True)
    final = rec / "dead.ts"
    Path(str(final) + ".part0").write_bytes(ts_packets(30))
    Path(str(final) + ".part1").write_bytes(ts_packets(20, 30) + b"\x47\x00")       # Absturz mitten im Paket
    row(env, "down01", mode="live", status="recording", start_ts=n - 100, end_ts=n - 50, path=str(final), parts=2)
    async with aiohttp.ClientSession() as http:
        mgr = new_manager(env, http, mgr_old.db)
        await mgr.start()
        r = await wait_until(lambda: (x := mgr.db.get("down01"))["status"] in ("done", "failed") and x, timeout=8)
        await mgr.shutdown()
    assert r["status"] == "done" and "nicht aktiv" in r["reason"]
    assert final.read_bytes() == ts_packets(50)                           # halbes Paket abgeschnitten
    assert [p.name for p in rec_files(env) if ".part" in p.name] == []
    assert json.loads(r["gaps"])[0]["to"] >= json.loads(r["gaps"])[0]["from"]
