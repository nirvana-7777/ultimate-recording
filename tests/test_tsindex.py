import re

import pytest

from app.recording.tsindex import NotIndexable, build_index, render_playlist
from tests.conftest import wait_until
from tests.test_recordings import event, finished, post
from tests.tsgen import make_ts


def write(tmp_path, data, name="a.ts"):
    p = tmp_path / name
    p.write_bytes(data)
    return p


def check_cover(index, size):
    pos = 0
    for c in index.chunks:
        assert c.offset == pos and c.length > 0 and c.length % 188 == 0
        pos += c.length
    assert pos == size


def test_video_stream_is_cut_at_keyframes_with_psi_first(tmp_path):
    data = make_ts(30)
    idx = build_index(write(tmp_path, data))
    check_cover(idx, len(data))
    assert idx.kind == "video" and len(idx.chunks) == 5
    assert [round(c.duration, 2) for c in idx.chunks] == [6.0] * 5
    assert round(idx.duration, 2) == 30.0
    for c in idx.chunks:                                           # jedes Stück beginnt mit dem PAT-Paket
        assert data[c.offset] == 0x47 and data[c.offset + 1] & 0x40 and data[c.offset + 2] == 0x00


def test_wraparound_of_the_33_bit_pts(tmp_path):
    data = make_ts(20, start_pts=(1 << 33) - 90000 * 7)           # PTS läuft nach 7 s über
    idx = build_index(write(tmp_path, data))
    check_cover(idx, len(data))
    assert round(idx.duration, 2) == 20.0 and all(c.duration > 5 for c in idx.chunks[:-1])


def test_stream_starting_mid_gop_and_without_psi_repeats(tmp_path):
    data = make_ts(20, skip_first_key=True, psi_before_key=False)
    idx = build_index(write(tmp_path, data))
    check_cover(idx, len(data))
    assert round(idx.duration, 2) == 20.0
    assert len(idx.chunks) >= 3                                    # ohne PSI-Wiederholung teilt es am Keyframe


def test_audio_only_is_cut_at_pes_boundaries(tmp_path):
    data = make_ts(20, video=False)
    idx = build_index(write(tmp_path, data))
    check_cover(idx, len(data))
    assert idx.kind == "audio" and len(idx.chunks) >= 3
    assert abs(idx.duration - 20.0) < 0.5


def test_trailing_partial_packet_is_ignored(tmp_path):
    data = make_ts(12) + b"\x47" * 100
    idx = build_index(write(tmp_path, data))
    assert idx.size == len(data) - 100


@pytest.mark.parametrize("data", [b"", b"\x00" * 188 * 10, b"\x47" + b"\x00" * 187 + (b"\x47" + b"\x1f\xff\x10" + b"\x00" * 184) * 5])
def test_unindexable_input_raises(tmp_path, data):
    with pytest.raises(NotIndexable):
        build_index(write(tmp_path, data))


def test_playlist_is_a_vod_byterange_list(tmp_path):
    data = make_ts(18)
    text = render_playlist(build_index(write(tmp_path, data)))
    assert text.startswith("#EXTM3U") and "#EXT-X-PLAYLIST-TYPE:VOD" in text and text.rstrip().endswith("#EXT-X-ENDLIST")
    ranges = re.findall(r"#EXT-X-BYTERANGE:(\d+)@(\d+)", text)
    assert ranges and sum(int(n) for n, _ in ranges) == len(data)
    assert text.count("\nfile.ts") == len(ranges)
    assert int(re.search(r"TARGETDURATION:(\d+)", text).group(1)) >= 6


async def test_index_is_built_when_a_recording_finishes_and_served(env):
    env.origin.add_hls("c1")
    env.converter.body = make_ts(20)
    rid = (await post(env)).json()["id"]
    done = await finished(env, rid)
    final = env.dirs["recordings"] / done["path"]
    assert final.with_suffix(".m3u8").exists()
    r = await env.client.get(f"/api/v1/recordings/{rid}/index.m3u8")
    assert r.status_code == 200 and r.headers["content-type"].startswith("application/vnd.apple.mpegurl")
    ranges = [(int(a), int(b)) for a, b in re.findall(r"BYTERANGE:(\d+)@(\d+)", r.text)]
    assert sum(a for a, _ in ranges) == final.stat().st_size
    part = await env.client.get(f"/api/v1/recordings/{rid}/file.ts", headers={"Range": f"bytes={ranges[1][1]}-{ranges[1][1] + 187}"})
    assert part.status_code == 206 and part.content[0] == 0x47        # Byte-Range zeigt auf ein Paket
    await env.client.delete(f"/api/v1/recordings/{rid}")
    assert not final.with_suffix(".m3u8").exists()


async def test_index_is_built_lazily_for_older_recordings(env):
    env.origin.add_hls("c1")
    env.converter.body = make_ts(14)
    rid = (await post(env)).json()["id"]
    done = await finished(env, rid)
    final = env.dirs["recordings"] / done["path"]
    final.with_suffix(".m3u8").unlink()                              # Aufnahme aus der Zeit vor M5
    r = await env.client.get(f"/api/v1/recordings/{rid}/index.m3u8")
    assert r.status_code == 200 and final.with_suffix(".m3u8").exists()


async def test_recording_without_programs_is_not_indexable_but_still_valid(env):
    env.origin.add_hls("c1")                                         # Fake liefert Pakete ohne PAT/PMT
    rid = (await post(env)).json()["id"]
    done = await finished(env, rid)
    assert done["status"] == "done"
    r = await env.client.get(f"/api/v1/recordings/{rid}/index.m3u8")
    assert (r.status_code, r.json()["error"]["code"]) == (409, "not_indexable")
    r = await env.client.get("/api/v1/recordings/nope/index.m3u8")
    assert r.status_code == 404
