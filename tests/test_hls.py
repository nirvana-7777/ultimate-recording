import re

import m3u8

from tests.conftest import create, wait_until
from tests.fakes import seg_bytes


def media_seq_urls(text):
    return [l for l in text.splitlines() if l and not l.startswith("#")]


async def test_hls_session_mirrors_all_audio_and_best_video(env):
    env.origin.add_hls("c1")
    r = await create(env, "c1")
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["format"] == "hls"
    assert body["manifest_url"] == f"http://test/api/v1/sessions/{body['session_id']}/master.m3u8"
    assert [t["id"] for t in body["tracks"]] == ["v0", "a0", "a1"]
    assert body["buffer_start_epoch"] is not None

    sid = body["session_id"]
    master = m3u8.loads((await env.client.get(f"/api/v1/sessions/{sid}/master.m3u8")).text)
    assert len(master.playlists) == 1
    assert master.playlists[0].stream_info.bandwidth == 5000000          # höchste Video-Variante
    assert [m.language for m in master.media] == ["de", "en"]             # alle Audiospuren
    assert not any(m.type == "SUBTITLES" for m in master.media)           # Untertitel entfallen

    pl_text = (await env.client.get(f"/api/v1/sessions/{sid}/t/v0.m3u8")).text
    pl = m3u8.loads(pl_text)
    assert len(pl.segments) == 5
    assert pl.media_sequence == 0
    assert "#EXT-X-ENDLIST" not in pl_text
    assert pl.segments[0].program_date_time is not None

    # Segmentbytes sind identisch zum Origin (lokale Zählung beginnt bei 0, Origin bei 0)
    for i, uri in enumerate(media_seq_urls(pl_text)):
        data = (await env.client.get(f"/api/v1/sessions/{sid}/t/{uri}")).content
        assert data == seg_bytes("v1080", i)
    a1 = media_seq_urls((await env.client.get(f"/api/v1/sessions/{sid}/t/a1.m3u8")).text)
    assert (await env.client.get(f"/api/v1/sessions/{sid}/t/{a1[0]}")).content == seg_bytes("a_en", 0)


async def newest_is(env, sid, head):
    t = (await env.client.get(f"/api/v1/sessions/{sid}/t/v0.m3u8")).text
    last = media_seq_urls(t)[-1]
    return (await env.client.get(f"/api/v1/sessions/{sid}/t/{last}")).content == seg_bytes("v1080", head)


async def test_buffer_grows_and_window_slides(env):
    env.origin.add_hls("c1", head=2, window=3)
    sid = (await create(env, "c1", window_s=10)).json()["session_id"]
    for _ in range(10):
        env.origin.channels["c1"]["head"] += 1
        head = env.origin.channels["c1"]["head"]
        await wait_until(lambda: newest_is(env, sid, head))
    text = (await env.client.get(f"/api/v1/sessions/{sid}/t/v0.m3u8")).text
    uris = media_seq_urls(text)
    assert 5 <= len(uris) <= 6                         # window_s=10, Segmente à 2 s
    first_seq = int(re.search(r"MEDIA-SEQUENCE:(\d+)", text).group(1))
    assert first_seq > 0
    # ältestes Segment ist aus dem Fenster gefallen: Datei weg
    gone = await env.client.get(f"/api/v1/sessions/{sid}/t/v0/0.ts")
    assert gone.status_code == 404
    info = (await env.client.get(f"/api/v1/sessions/{sid}")).json()
    assert info["bytes"] > 0


async def test_origin_gap_marks_discontinuity(env):
    env.origin.add_hls("c1", head=4, window=5)
    sid = (await create(env, "c1")).json()["session_id"]
    env.origin.channels["c1"]["head"] += 30          # Origin springt weit voraus
    async def has_disc():
        t = (await env.client.get(f"/api/v1/sessions/{sid}/t/v0.m3u8")).text
        return "#EXT-X-DISCONTINUITY" in t
    assert await wait_until(has_disc)


async def test_token_rotation_refreshes_origin(env):
    env.origin.add_hls("c1", head=4, window=5)
    sid = (await create(env, "c1")).json()["session_id"]
    env.origin.rotate_token("t2")                     # Origin verlangt neuen Token, Backend kennt ihn
    env.origin.channels["c1"]["head"] += 2
    async def got_new():
        t = (await env.client.get(f"/api/v1/sessions/{sid}/t/v0.m3u8")).text
        return len(media_seq_urls(t)) >= 7
    assert await wait_until(got_new, timeout=8)
    assert (await env.client.get(f"/api/v1/sessions/{sid}")).json()["state"] == "running"


async def test_fmp4_init_segment_is_mirrored(env):
    env.origin.add_hls("c1", fmp4=True)
    sid = (await create(env, "c1")).json()["session_id"]
    text = (await env.client.get(f"/api/v1/sessions/{sid}/t/v0.m3u8")).text
    m = re.search(r'#EXT-X-MAP:URI="([^"]+)"', text)
    assert m
    assert (await env.client.get(f"/api/v1/sessions/{sid}/t/{m.group(1)}")).content == seg_bytes("init", "init")
    assert media_seq_urls(text)[0].endswith(".m4s")


async def test_reuse_session_heartbeat_and_grace(env):
    env.origin.add_hls("c1")
    r1 = await create(env, "c1", client_id="A")
    r2 = await create(env, "c1", client_id="B")
    assert (r1.status_code, r2.status_code) == (201, 200)
    sid = r1.json()["session_id"]
    assert r2.json()["session_id"] == sid
    assert (await env.client.get(f"/api/v1/sessions/{sid}")).json()["viewers"] == 2

    assert (await env.client.delete(f"/api/v1/sessions/{sid}", params={"client_id": "A"})).status_code == 204
    assert (await env.client.put(f"/api/v1/sessions/{sid}/heartbeat", json={"client_id": "B"})).status_code == 200
    session_dir = env.dirs["timeshift"] / sid
    assert session_dir.exists()
    await env.client.delete(f"/api/v1/sessions/{sid}", params={"client_id": "B"})
    # Grace = 1 s, dann ist die Session samt Dateien weg
    await wait_until(lambda: not session_dir.exists(), timeout=6)
    assert (await env.client.get(f"/api/v1/sessions/{sid}")).status_code == 404


async def test_viewer_timeout_without_heartbeat(env):
    env.origin.add_hls("c1")
    sid = (await create(env, "c1")).json()["session_id"]
    session_dir = env.dirs["timeshift"] / sid
    await wait_until(lambda: not session_dir.exists(), timeout=8)   # viewer_timeout 1 s + grace 1 s


async def test_rejections(env):
    env.origin.add_hls("clear")
    env.origin.add_hls("enc", encrypted=True)
    env.origin.add_hls("wv")
    env.origin.add_hls("nohdr")
    env.backend.drm["wv"] = {"com.widevine.alpha": {"license": "x"}}
    env.backend.drm["nohdr"] = None

    r = await create(env, "wv")
    assert (r.status_code, r.json()["error"]["code"]) == (409, "drm_not_supported")
    r = await create(env, "enc")
    assert (r.status_code, r.json()["error"]["code"]) == (409, "drm_not_supported")
    r = await create(env, "nohdr")
    assert (r.status_code, r.json()["error"]["code"]) == (409, "drm_unknown")
    r = await create(env, "missing")
    assert (r.status_code, r.json()["error"]["code"]) == (404, "channel_not_found")
    # abgelehnte Sessions hinterlassen nichts auf der Platte
    assert [p for p in env.dirs["timeshift"].iterdir()] == []


async def test_session_limit(env):
    for i in range(4):
        env.origin.add_hls(f"c{i}")
    for i in range(3):
        assert (await create(env, f"c{i}")).status_code == 201
    r = await create(env, "c3")
    assert (r.status_code, r.json()["error"]["code"]) == (503, "sessions_exhausted")


async def test_disk_quota_evicts_oldest(env):
    env.origin.add_hls("c1", head=9, window=10)
    env.settings.timeshift_max_bytes = 3 * 1000              # Quota je Session = 1000 Bytes (ein Zeitschritt = 440)
    sid = (await create(env, "c1")).json()["session_id"]
    info = (await env.client.get(f"/api/v1/sessions/{sid}")).json()
    assert 0 < info["bytes"] <= 1000
    for track in ("v0", "a0", "a1"):
        t = (await env.client.get(f"/api/v1/sessions/{sid}/t/{track}.m3u8")).text
        assert 1 <= len(media_seq_urls(t)) <= 3             # ältere Segmente wurden verdrängt, mindestens eins bleibt


async def test_playback_rejects_path_tricks(env):
    env.origin.add_hls("c1")
    sid = (await create(env, "c1")).json()["session_id"]
    for bad in ("..%2f..%2fetc%2fpasswd", "x.ts.tmp.exe"):
        r = await env.client.get(f"/api/v1/sessions/{sid}/t/v0/{bad}")
        assert r.status_code == 404
    r = await env.client.get(f"/api/v1/sessions/{sid}/manifest.mpd")
    assert r.status_code == 404                                 # falsches Format
