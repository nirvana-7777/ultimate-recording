"""Synthetische MPEG-TS-Streams für Tests (PAT, PMT, Video-/Audio-PES mit PTS und RAI)."""

SYNC = 0x47


def _pkt(pid, payload, pusi=False, rai=False, cc=0):
    """Ein 188-Byte-Paket; zu kurze Payloads werden mit Adaptation-Stuffing aufgefüllt."""
    head = bytes([SYNC, (0x40 if pusi else 0) | (pid >> 8), pid & 0xFF])
    cap = 184 - (2 if rai else 0)
    assert len(payload) <= cap
    if len(payload) == cap and not rai:
        return head + bytes([0x10 | (cc & 15)]) + payload
    af_len = 183 - len(payload)                          # Adaptation-Länge ohne Längenbyte
    af = bytes([af_len])
    if af_len > 0:
        flags = 0x40 if rai else 0x00
        af += bytes([flags]) + b"\xff" * (af_len - 1)
    return head + bytes([0x30 | (cc & 15)]) + af + payload


def _psi(pid, table):
    return _pkt(pid, b"\x00" + table, pusi=True)


def pat(pmt_pid):
    body = bytes([0x00, 0xB0, 13, 0x00, 0x01, 0xC1, 0x00, 0x00, 0x00, 0x01, 0xE0 | (pmt_pid >> 8), pmt_pid & 0xFF])
    return _psi(0, body + b"\x00\x00\x00\x00")


def pmt(pmt_pid, streams):
    es = b"".join(bytes([t, 0xE0 | (p >> 8), p & 0xFF, 0xF0, 0x00]) for t, p in streams)
    length = 9 + len(es) + 4
    body = bytes([0x02, 0xB0 | (length >> 8), length & 0xFF, 0x00, 0x01, 0xC1, 0x00, 0x00, 0xE1, 0x00, 0xF0, 0x00]) + es
    return _psi(pmt_pid, body + b"\x00\x00\x00\x00")


def pes(stream_id, pts, payload_len):
    p = pts & ((1 << 33) - 1)
    pts_bytes = bytes([0x21 | ((p >> 29) & 0x0E), (p >> 22) & 0xFF, 0x01 | ((p >> 14) & 0xFE),
                       (p >> 7) & 0xFF, 0x01 | ((p << 1) & 0xFE)])
    return b"\x00\x00\x01" + bytes([stream_id, 0, 0, 0x80, 0x80, 5]) + pts_bytes + b"\xaa" * payload_len


def pes_packets(pid, data, rai, cc_start):
    out, pos, cc = [], 0, cc_start
    while pos < len(data):
        first = pos == 0
        cap = 184 - (2 if first and rai else 0)
        out.append(_pkt(pid, data[pos:pos + cap], pusi=first, rai=first and rai, cc=cc))
        pos += cap
        cc += 1
    return out


def make_ts(seconds=30, fps=25, gop=50, start_pts=90000, audio=True, video=True, psi_before_key=True,
            skip_first_key=False, pmt_pid=0x1000, vpid=0x100, apid=0x101):
    """Gültiger TS: `gop` Frames pro Keyframe-Abstand, PTS in 90-kHz-Ticks, PAT/PMT vor jedem Keyframe."""
    streams = ([(0x1B, vpid)] if video else []) + ([(0x0F, apid)] if audio else [])
    out = [pat(pmt_pid), pmt(pmt_pid, streams)]
    frames = int(seconds * fps)
    step = 90000 // fps
    vcc = acc = 0
    for n in range(frames):
        pts = start_pts + n * step
        key = n % gop == 0
        if psi_before_key and key and n > 0:
            out += [pat(pmt_pid), pmt(pmt_pid, streams)]
        if video:
            pk = pes_packets(vpid, pes(0xE0, pts, 600 if key else 150), rai=key and not (skip_first_key and n == 0), cc_start=vcc)
            vcc += len(pk)
            out += pk
        if audio and n % 3 == 0:
            pk = pes_packets(apid, pes(0xC0, pts, 200), rai=False, cc_start=acc)
            acc += len(pk)
            out += pk
    return b"".join(out)
