"""Byte-Range-HLS-Index für eine MPEG-TS-Aufnahme (Web-Wiedergabe mit Seek).

Der Index ist kein Konverter: Die Datei bleibt unverändert. Der Dienst liest sie einmal, findet die
Keyframes (random_access_indicator im Adaptation Field des Video-PID) und schreibt eine VOD-Playlist mit
EXT-X-BYTERANGE, die auf Stücke derselben .ts-Datei zeigt. Jedes Stück beginnt wenn möglich beim letzten
PAT-Paket vor dem Keyframe, damit PAT/PMT im Stück stehen. Audio-only-Aufnahmen werden an PES-Grenzen geteilt.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path

TS_PACKET = 188
VIDEO_TYPES = {0x01, 0x02, 0x1B, 0x24, 0x10}
AUDIO_TYPES = {0x03, 0x04, 0x0F, 0x11, 0x81, 0x87}
PTS_WRAP = 1 << 33
CLOCK = 90000.0


class NotIndexable(Exception):
    """Die Datei enthält kein erkennbares Video-/Audio-Programm."""


@dataclass
class Chunk:
    offset: int
    length: int
    duration: float


@dataclass
class TsIndex:
    chunks: list[Chunk]
    duration: float
    pid: int
    kind: str                     # video | audio

    @property
    def size(self) -> int:
        return sum(c.length for c in self.chunks)


def _pts(p: bytes | memoryview, at: int) -> int | None:
    """PTS aus einem PES-Header ab Position `at` (Startcode) oder None."""
    if p[at] != 0 or p[at + 1] != 0 or p[at + 2] != 1:
        return None
    if not (p[at + 7] & 0x80):
        return None
    b = p[at + 9: at + 14]
    if len(b) < 5:
        return None
    return (((b[0] >> 1) & 7) << 30) | (b[1] << 22) | ((b[2] >> 1) << 15) | (b[3] << 7) | (b[4] >> 1)


def _payload_start(buf, i: int) -> int | None:
    """Offset des Payloads im Paket bei i, oder None ohne Payload."""
    afc = (buf[i + 3] >> 4) & 3
    if afc & 1 == 0:
        return None
    return i + 4 + (buf[i + 4] + 1 if afc & 2 else 0)


def _find_pids(data: bytes) -> tuple[int, str]:
    """PAT -> PMT -> (PID, 'video'|'audio') aus den ersten Paketen."""
    pmt_pid = None
    for i in range(0, len(data) - TS_PACKET + 1, TS_PACKET):
        if data[i] != 0x47:
            continue
        pid = ((data[i + 1] & 0x1F) << 8) | data[i + 2]
        if not data[i + 1] & 0x40:
            continue
        p = _payload_start(data, i)
        if p is None or p >= i + TS_PACKET:
            continue
        start = p + 1 + data[p]                             # pointer_field
        if pid == 0 and pmt_pid is None and data[start] == 0x00:
            length = ((data[start + 1] & 0x0F) << 8) | data[start + 2]
            for e in range(start + 8, min(start + 3 + length - 4, i + TS_PACKET - 4), 4):
                prog = (data[e] << 8) | data[e + 1]
                if prog != 0:
                    pmt_pid = ((data[e + 2] & 0x1F) << 8) | data[e + 3]
                    break
        elif pmt_pid is not None and pid == pmt_pid and data[start] == 0x02:
            length = ((data[start + 1] & 0x0F) << 8) | data[start + 2]
            info = ((data[start + 10] & 0x0F) << 8) | data[start + 11]
            e = start + 12 + info
            end = min(start + 3 + length - 4, i + TS_PACKET)
            video = audio = None
            while e + 5 <= end:
                stype = data[e]
                epid = ((data[e + 1] & 0x1F) << 8) | data[e + 2]
                es_len = ((data[e + 3] & 0x0F) << 8) | data[e + 4]
                if stype in VIDEO_TYPES and video is None:
                    video = epid
                elif stype in AUDIO_TYPES and audio is None:
                    audio = epid
                e += 5 + es_len
            if video is not None:
                return video, "video"
            if audio is not None:
                return audio, "audio"
    raise NotIndexable("kein PAT/PMT mit Video- oder Audio-Stream gefunden")


def build_index(path: Path, target: float = 6.0, chunk_packets: int = 16384) -> TsIndex:
    size = path.stat().st_size // TS_PACKET * TS_PACKET
    if size == 0:
        raise NotIndexable("leere Datei")
    with open(path, "rb") as f:
        head = f.read(min(size, 4 * 1024 * 1024))
        vpid, kind = _find_pids(head)
        f.seek(0)

        chunks: list[Chunk] = []
        seg_start = 0
        seg_pts: float | None = None            # PTS (Sekunden, entrollt) am Segmentanfang
        last_pat = -1
        wrap_add = 0
        prev_raw: int | None = None
        first_pts: float | None = None
        last_pts = 0.0
        pusi_count = 0
        offset = 0
        while offset < size:
            buf = f.read(min(chunk_packets * TS_PACKET, size - offset))
            n = len(buf)
            for i in range(0, n - TS_PACKET + 1, TS_PACKET):
                b1 = buf[i + 1]
                if not b1 & 0x40:                # nur Paketstarts sind interessant
                    continue
                pid = ((b1 & 0x1F) << 8) | buf[i + 2]
                if pid == 0:
                    last_pat = offset + i
                    continue
                if pid != vpid:
                    continue
                pstart = _payload_start(buf, i)
                if pstart is None or pstart + 14 > i + TS_PACKET:
                    continue
                raw = _pts(buf, pstart)
                if raw is None:
                    continue
                if prev_raw is not None and raw < prev_raw - PTS_WRAP // 2:
                    wrap_add += PTS_WRAP
                prev_raw = raw
                pts = (raw + wrap_add) / CLOCK
                pusi_count += 1
                if first_pts is None:
                    first_pts = pts
                    seg_pts = pts
                last_pts = max(last_pts, pts)
                afc = (buf[i + 3] >> 4) & 3
                key = kind == "audio" or (afc & 2 and buf[i + 4] > 0 and bool(buf[i + 5] & 0x40))
                if key and seg_pts is not None and pts - seg_pts >= target:
                    cut = last_pat if last_pat > seg_start else offset + i
                    if cut > seg_start:
                        chunks.append(Chunk(seg_start, cut - seg_start, pts - seg_pts))
                        seg_start, seg_pts = cut, pts
            offset += n
        if first_pts is None:
            raise NotIndexable("keine PES-Pakete mit Zeitstempel im Stream")
        frame = (last_pts - first_pts) / max(1, pusi_count - 1) if pusi_count > 1 else 0.04
        end_pts = last_pts + frame
        chunks.append(Chunk(seg_start, size - seg_start, max(0.001, end_pts - seg_pts)))
    return TsIndex(chunks=chunks, duration=end_pts - first_pts, pid=vpid, kind=kind)


def render_playlist(index: TsIndex, uri: str = "file.ts") -> str:
    target = max(1, math.ceil(max(c.duration for c in index.chunks)))
    lines = ["#EXTM3U", "#EXT-X-VERSION:4", f"#EXT-X-TARGETDURATION:{target}",
             "#EXT-X-MEDIA-SEQUENCE:0", "#EXT-X-PLAYLIST-TYPE:VOD", "#EXT-X-INDEPENDENT-SEGMENTS"]
    for c in index.chunks:
        lines += [f"#EXTINF:{c.duration:.3f},", f"#EXT-X-BYTERANGE:{c.length}@{c.offset}", uri]
    lines.append("#EXT-X-ENDLIST")
    return "\n".join(lines) + "\n"
