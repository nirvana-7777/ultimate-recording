import re
import xml.etree.ElementTree as ET

import pytest

from app.timeshift.dash import expand_template, parse_iso_duration
from tests.conftest import create, wait_until
from tests.fakes import AST, seg_bytes

NS = {"m": "urn:mpeg:dash:schema:mpd:2011"}


async def get_mpd(env, sid):
    r = await env.client.get(f"/api/v1/sessions/{sid}/manifest.mpd")
    assert r.status_code == 200, r.text
    return ET.fromstring(r.text), r.text


def timeline(rep):
    out = []
    for s in rep.find("m:SegmentTemplate/m:SegmentTimeline", NS).findall("m:S", NS):
        out.append((int(s.get("t")), int(s.get("d")), int(s.get("r") or 0)))
    return out


async def test_dash_timeline_mirrors_best_video_and_all_audio(env):
    env.origin.add_dash("d1")
    r = await create(env, "d1")
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["format"] == "dash"
    assert body["manifest_url"].endswith("/manifest.mpd")
    assert [t["id"] for t in body["tracks"]] == ["v0", "a0", "a1"]
    sid = body["session_id"]

    root, text = await get_mpd(env, sid)
    assert root.get("type") == "dynamic"
    assert root.get("availabilityStartTime") == AST                   # Zeitbasis wie im Origin
    assert root.get("timeShiftBufferDepth") == "PT3660S"             # window_s + 60
    asets = root.findall(".//m:AdaptationSet", NS)
    assert [a.get("contentType") for a in asets] == ["video", "audio", "audio"]
    assert [a.get("lang") for a in asets[1:]] == ["de", "en"]
    video_rep = asets[0].find("m:Representation", NS)
    assert video_rep.get("id") == "v1080"                              # höchste Bandbreite
    assert len(asets[0].findall("m:Representation", NS)) == 1
    assert asets[1].find("m:Role", NS) is not None                     # Kinder bleiben erhalten
    assert "BaseURL" not in text and "ContentProtection" not in text
    assert timeline(video_rep) == [(0, 2000, 4)]                       # 5 Segmente, r=4

    tmpl = video_rep.find("m:SegmentTemplate", NS)
    init = await env.client.get(f"/api/v1/sessions/{sid}/" + tmpl.get("initialization"))
    assert init.content == seg_bytes("v1080", "init.mp4")
    seg_url = tmpl.get("media").replace("$Time$", "4000")
    assert (await env.client.get(f"/api/v1/sessions/{sid}/{seg_url}")).content == seg_bytes("v1080", "seg_4000.m4s")


async def test_dash_grows_and_window_slides(env):
    env.origin.add_dash("d1", head=2, window=3)
    sid = (await create(env, "d1", window_s=10)).json()["session_id"]

    async def newest(head):
        root, _ = await get_mpd(env, sid)
        t, d, r = timeline(root.find(".//m:AdaptationSet/m:Representation", NS))[-1]
        return t + d * r + d == (head + 1) * 2000

    for _ in range(10):
        env.origin.channels["d1"]["head"] += 1
        head = env.origin.channels["d1"]["head"]
        await wait_until(lambda: newest(head), timeout=8)
    root, _ = await get_mpd(env, sid)
    runs = timeline(root.find(".//m:AdaptationSet/m:Representation", NS))
    count = sum(r + 1 for _, _, r in runs)
    assert 5 <= count <= 6                                              # 10 s Fenster bei 2 s Segmenten
    assert runs[0][0] > 0
    gone = await env.client.get(f"/api/v1/sessions/{sid}/t/v0/0_0.m4s")
    assert gone.status_code == 404


async def _total(env, sid):
    return (await env.client.get(f"/api/v1/sessions/{sid}")).json()["buffer_end"] is not None


async def test_dash_number_template(env):
    env.origin.add_dash("d1", mode="number")
    r = await create(env, "d1")
    assert r.status_code == 201, r.text
    sid = r.json()["session_id"]
    root, _ = await get_mpd(env, sid)
    video = root.find(".//m:AdaptationSet/m:Representation", NS)
    runs = timeline(video)
    assert runs and all(d == 2000 for _, d, _ in runs)                 # Number-Origin -> lokale Timeline
    assert sum(r + 1 for _, _, r in runs) >= 10


async def test_dash_period_change_adds_local_period(env):
    env.origin.add_dash("d1", head=3, window=10, period2_from=6)
    sid = (await create(env, "d1")).json()["session_id"]
    root, _ = await get_mpd(env, sid)
    assert len(root.findall("m:Period", NS)) == 1
    env.origin.channels["d1"]["head"] = 9                                # Period p1 erscheint
    async def two():
        root, _ = await get_mpd(env, sid)
        return len(root.findall("m:Period", NS)) == 2
    await wait_until(two, timeout=8)
    root, _ = await get_mpd(env, sid)
    p0, p1 = root.findall("m:Period", NS)
    assert p1.get("start") == "PT12.000S"
    init1 = p1.find(".//m:SegmentTemplate", NS).get("initialization")
    assert (await env.client.get(f"/api/v1/sessions/{sid}/{init1}")).status_code == 200
    media1 = p1.find(".//m:SegmentTemplate", NS).get("media")
    assert media1.startswith("t/v0/1_")
    assert (await env.client.get(f"/api/v1/sessions/{sid}/" + media1.replace("$Time$", "12000"))).status_code == 200


@pytest.mark.parametrize("kwargs,code", [
    ({"protected": True}, "drm_not_supported"),
    ({"segment_base": True}, "format_not_supported"),
    ({"static": True}, "format_not_supported"),
])
async def test_dash_rejections(env, kwargs, code):
    env.origin.add_dash("d1", **kwargs)
    r = await create(env, "d1")
    assert (r.status_code, r.json()["error"]["code"]) == (409, code)
    assert list(env.dirs["timeshift"].iterdir()) == []


def test_template_expansion_and_durations():
    assert expand_template("$RepresentationID$/seg_$Time$.m4s", "v1", time=4000) == "v1/seg_4000.m4s"
    assert expand_template("s$Number%05d$_$Bandwidth$.m4s", "v1", number=42, bandwidth=5000) == "s00042_5000.m4s"
    assert expand_template("a$$b/$Number$", "v1", number=3) == "a$b/3"
    assert parse_iso_duration("PT1H2M3.5S") == 3723.5
    assert parse_iso_duration("PT2S") == 2.0
    assert parse_iso_duration("P1DT1S") == 86401.0
    assert parse_iso_duration("nope") is None
