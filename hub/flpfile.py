"""Minimal FLP event-stream reader/writer: find + rewrite sample paths (event 196)."""
import os
import struct

TEXT_SAMPLE_PATH = 196


def _varint(data, pos):
    n = shift = 0
    while True:
        b = data[pos]
        pos += 1
        n |= (b & 0x7F) << shift
        if not b & 0x80:
            return n, pos
        shift += 7


def _enc_varint(n):
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


# FL 2026 writes event 0xAC with a 3-byte payload (not the classic DWORD).
# Try known layouts; keep the first that walks exactly to the end of FLdt.
LAYOUTS = ({0xAC: 3}, {})


def _walk(data, pos, end, special):
    events = []
    while pos < end:
        eid = data[pos]
        pos += 1
        if eid in special:
            n = special[eid]
        elif eid < 64:
            n = 1
        elif eid < 128:
            n = 2
        elif eid < 192:
            n = 4
        else:
            n, pos = _varint(data, pos)
        if pos + n > end:
            return None
        events.append((eid, data[pos:pos + n]))
        pos += n
    return events if pos == end else None


def parse(data):
    """-> (header_bytes, [(id, payload_bytes)])"""
    if data[:4] != b"FLhd":
        raise ValueError("not an FLP file")
    hlen = struct.unpack("<I", data[4:8])[0]
    pos = 8 + hlen
    if data[pos:pos + 4] != b"FLdt":
        raise ValueError("FLdt chunk missing")
    dlen = struct.unpack("<I", data[pos + 4:pos + 8])[0]
    header = data[:pos]
    pos += 8
    end = pos + dlen
    if end != len(data):
        raise ValueError("FLdt size mismatch")
    for special in LAYOUTS:
        try:
            events = _walk(data, pos, end, special)
        except IndexError:
            events = None
        if events is not None and build(header, events) == bytes(data):
            return header, events
    raise ValueError("unknown FLP event layout")


def build(header, events):
    body = bytearray()
    for eid, payload in events:
        body.append(eid)
        if eid >= 192:
            body += _enc_varint(len(payload))
        body += payload
    return bytes(header) + b"FLdt" + struct.pack("<I", len(body)) + bytes(body)


def _dec(payload):
    try:
        return payload.decode("utf-16-le").rstrip("\x00")
    except UnicodeDecodeError:
        return payload.decode("latin-1").rstrip("\x00")


def _enc(text):
    return (text + "\x00").encode("utf-16-le")


def sample_paths(data):
    _, events = parse(data)
    return [_dec(p) for eid, p in events if eid == TEXT_SAMPLE_PATH and len(p) > 2]


def rewrite_samples(data, mapping):
    """mapping: original path text -> new path text"""
    header, events = parse(data)
    out = []
    for eid, p in events:
        if eid == TEXT_SAMPLE_PATH and len(p) > 2:
            old = _dec(p)
            if old in mapping:
                p = _enc(mapping[old])
        out.append((eid, p))
    return build(header, out)


def resolve(path_text, fl_dir=None):
    """Expand FL placeholders. Returns (abs_path or None, is_factory)."""
    t = path_text
    if t.startswith("%FLStudioFactoryData%"):
        return None, True
    if t.startswith("%FLStudioUserData%"):
        base = os.path.join(os.path.expanduser("~"), "Documents", "Image-Line", "FL Studio")
        t = base + t[len("%FLStudioUserData%"):]
    t = os.path.expandvars(t)
    return (t if os.path.isfile(t) else None), False
