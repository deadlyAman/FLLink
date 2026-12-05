# name=FLLink
# url=https://localhost/fllink
"""
FLLink - live multiplayer sync for FL Studio.

Runs as a MIDI controller script (attach to the "FLLink" MIDI input).
Talks to FLLink Hub on 127.0.0.1:47801; the hub does networking + project files.

State model: every syncable value has a string key ("mv:3" = mixer 3 volume).
The script polls values round-robin within a time budget, sends changes,
and applies remote changes with echo suppression.
"""
import os
import sys
import time

# FL's sandbox only lets a controller script write inside its own folder (= cwd).
_LOGP = os.path.join(os.getcwd(), "fllink.log")


def log(*a):
    msg = " ".join(str(x) for x in a)
    try:
        with open(_LOGP, "a", encoding="utf-8") as f:
            f.write("%s [%d] %s\n" % (time.strftime("%H:%M:%S"), os.getpid(), msg))
    except Exception:
        pass
    print(msg)


log("FLLink: module load, python", sys.version.split()[0], "exe", sys.executable)
log("FLLink: sys.path", sys.path)
try:
    import json
    import random
    import select
    import socket
    import struct
except Exception as _e:
    log("FLLink: IMPORT FAILED", repr(_e))
    raise

import channels
import general
import midi
import mixer
import patterns
import playlist
import plugins
import transport
import ui

try:                                         # FL 2026 internal module (Gopher/MCP tools)
    import ilmcp
    HAVE_MCP = hasattr(ilmcp, "runPRScript")
    log("FLLink: ilmcp ok", [f for f in dir(ilmcp) if not f.startswith("_")])
except Exception as _e:
    ilmcp = None
    HAVE_MCP = False
    log("FLLink: ilmcp unavailable", repr(_e))

HUB_PORTS = [47801, 47802, 47803, 47804]
EXTERNAL = False     # True when run by fllink_core.dll: it owns the socket, we only queue frames   # a busy hub (already has an FL) -> try the next
SCAN_BUDGET = 0.003      # s per idle tick, general round-robin
PRIO_BUDGET = 0.0015     # s per idle tick, focused plugin + transport
APPLY_BUDGET = 0.008     # s per idle tick, applying incoming ops
MAX_PARAMS = 1024        # params scanned per plugin
GRID_MAX = 256           # step sequencer positions scanned
SUPPRESS = 0.6           # s a key stays muted after a remote write
REBUILD_EVERY = 2.0      # s between key-list rebuilds
PIM = midi.PIM_None
W_MIXER = getattr(midi, "widMixer", 0)
W_RACK = getattr(midi, "widChannelRack", 1)
W_PLAYLIST = getattr(midi, "widPlaylist", 2)
W_PROLL = getattr(midi, "widPianoRoll", 3)
TMP = os.path.join(os.environ.get("TEMP", os.path.expanduser("~")), "FLLink")
RPATH = os.path.join(TMP, "pr_read.json")
WPATH = os.path.join(TMP, "pr_write.json")

# Piano-roll scripts run by ilmcp.runPRScript. Work happens at module level;
# apply() is a no-op in case FL calls it too.
READER_SRC = """
import flpianoroll as _f, json as _j
def _fllink():
    s = _f.score
    out = []
    full = s.noteCount == 0
    for i in range(s.noteCount):
        n = s.getNote(i)
        if not n.selected:
            full = True
        out.append([n.number, n.time, n.length, round(n.velocity, 4), round(n.pan, 4),
                    round(n.release, 4), n.color, round(n.fcut, 4), round(n.fres, 4),
                    n.pitchofs, int(n.slide), int(n.porta), int(n.muted), n.group, n.repeats])
    out.sort()
    with open(%(path)r, "w") as fh:
        _j.dump({"tok": %(tok)r, "full": full, "ppq": s.PPQ, "notes": out}, fh)
_fllink()
def apply(form):
    pass
"""

WRITER_SRC = """
import flpianoroll as _f, json as _j
def _fllink():
    with open(%(path)r) as fh:
        d = _j.load(fh)
    s = _f.score
    s.clearNotes(True)
    for v in d["notes"]:
        n = _f.Note()
        n.number = v[0]; n.time = v[1]; n.length = v[2]
        n.velocity = v[3]; n.pan = v[4]; n.release = v[5]; n.color = v[6]
        n.fcut = v[7]; n.fres = v[8]; n.pitchofs = v[9]
        n.slide = bool(v[10]); n.porta = bool(v[11]); n.muted = bool(v[12])
        n.group = v[13]; n.repeats = v[14]
        s.addNote(n)
_fllink()
def apply(form):
    pass
"""

# ---------------------------------------------------------------- helpers

def _f(v):
    return round(float(v), 5)


def _plug_name(idx, slot, glob):
    try:
        if plugins.isValid(idx, slot, glob):
            return plugins.getPluginName(idx, slot, False, glob)
    except Exception:
        pass
    return ""


def _rack_list():
    return [_plug_name(c, -1, True) or ("~" + channels.getChannelName(c, True))
            for c in range(channels.channelCount(True))]


def _set_grid(p, c, pos, v):
    cur = patterns.patternNumber()
    if p != cur:
        if p < 1 or p > patterns.patternCount():
            return
        patterns.jumpToPattern(p)
        channels.setGridBit(c, pos, bool(v), True)
        patterns.jumpToPattern(cur)
    else:
        channels.setGridBit(c, pos, bool(v), True)


def _set_play(v):
    if v and not transport.isPlaying():
        transport.start()
    elif not v and transport.isPlaying():
        transport.stop()


def _set_rec(v):
    if bool(v) != bool(transport.isRecording()):
        transport.record()


def _set_arm(t, v):
    if bool(v) != bool(mixer.isTrackArmed(t)):
        mixer.armTrack(t)


def _set_loopmode(v):
    if transport.getLoopMode() != v:
        transport.setLoopMode()


def _set_route(a, b, v):
    mixer.setRouteTo(a, b, bool(v), True)


def _set_slots(t, v):
    mixer.enableTrackSlots(t, bool(v))


def _set_tempo(v):
    general.processRECEvent(midi.REC_Tempo, int(round(v * 1000)),
                            midi.REC_Control | midi.REC_UpdateControl)


# kind -> (getter(*args), setter(*args, value), human label)
K = {
    # transport / global
    "bpm": (lambda: _f(general.processRECEvent(midi.REC_Tempo, 0, midi.REC_GetValue) / 1000.0), _set_tempo, "tempo"),
    "tp":  (lambda: int(transport.isPlaying()), _set_play, "play/stop"),
    "lm":  (lambda: int(transport.getLoopMode()), _set_loopmode, "pattern/song mode"),
    "rec": (lambda: int(transport.isRecording()), _set_rec, "record"),
    "ma": (lambda t: int(mixer.isTrackArmed(t)), _set_arm, "mixer {0} arm"),
    # mixer track t
    "mn": (lambda t: mixer.getTrackName(t), lambda t, v: mixer.setTrackName(t, v), "mixer {0} name"),
    "mc": (lambda t: mixer.getTrackColor(t), lambda t, v: mixer.setTrackColor(t, v), "mixer {0} color"),
    "mv": (lambda t: _f(mixer.getTrackVolume(t)), lambda t, v: mixer.setTrackVolume(t, v, PIM), "mixer {0} volume"),
    "mp": (lambda t: _f(mixer.getTrackPan(t)), lambda t, v: mixer.setTrackPan(t, v, PIM), "mixer {0} pan"),
    "ms": (lambda t: _f(mixer.getTrackStereoSep(t)), lambda t, v: mixer.setTrackStereoSep(t, v, PIM), "mixer {0} stereo sep"),
    "mm": (lambda t: int(mixer.isTrackMuted(t)), lambda t, v: mixer.muteTrack(t, 1 if v else 0), "mixer {0} mute"),
    "mx": (lambda t: int(mixer.isTrackSlotsEnabled(t)), _set_slots, "mixer {0} FX on/off"),
    "eg": (lambda t, b: _f(mixer.getEqGain(t, b)), lambda t, b, v: mixer.setEqGain(t, b, v), "mixer {0} EQ{1} gain"),
    "ef": (lambda t, b: _f(mixer.getEqFrequency(t, b)), lambda t, b, v: mixer.setEqFrequency(t, b, v), "mixer {0} EQ{1} freq"),
    "eb": (lambda t, b: _f(mixer.getEqBandwidth(t, b)), lambda t, b, v: mixer.setEqBandwidth(t, b, v), "mixer {0} EQ{1} bw"),
    "mr": (lambda a, b: int(mixer.getRouteSendActive(a, b)), _set_route, "route {0}->{1}"),
    # channel c (global index)
    "cn": (lambda c: channels.getChannelName(c, True), lambda c, v: channels.setChannelName(c, v, True), "channel {0} name"),
    "cc": (lambda c: channels.getChannelColor(c, True), lambda c, v: channels.setChannelColor(c, v, True), "channel {0} color"),
    "cv": (lambda c: _f(channels.getChannelVolume(c, False, True)), lambda c, v: channels.setChannelVolume(c, v, PIM, True), "channel {0} volume"),
    "cp": (lambda c: _f(channels.getChannelPan(c, True)), lambda c, v: channels.setChannelPan(c, v, PIM, True), "channel {0} pan"),
    "ci": (lambda c: _f(channels.getChannelPitch(c, 0, True)), lambda c, v: channels.setChannelPitch(c, v, 0, PIM, True), "channel {0} pitch"),
    "cm": (lambda c: int(channels.isChannelMuted(c, True)), lambda c, v: channels.muteChannel(c, 1 if v else 0, True), "channel {0} mute"),
    "cf": (lambda c: channels.getTargetFxTrack(c, True), lambda c, v: channels.setTargetFxTrack(c, v, True), "channel {0} mixer track"),
    "g":  (lambda p, c, s: int(channels.getGridBit(c, s, True)) if p == patterns.patternNumber() else None,
           _set_grid, "step {2} ch {1} pat {0}"),
    # plugin names: nc guards param writes; nf + chs drive live add/remove (ilmcp)
    "nc": (lambda c: _plug_name(c, -1, True), None, None),
    "nf": (lambda t, s: _plug_name(t, s, False), None, "mixer {0} slot {1} plugin"),
    "chs": (lambda: _rack_list(), None, "channel rack"),
    # plugin params
    "pc": (lambda c, i: _f(plugins.getParamValue(i, c, -1, True)),
           lambda c, i, v: plugins.setParamValue(v, i, c, -1, PIM, True), "channel {0} plugin param {1}"),
    "pf": (lambda t, s, i: _f(plugins.getParamValue(i, t, s)),
           lambda t, s, i, v: plugins.setParamValue(v, i, t, s, PIM), "mixer {0} slot {1} param {2}"),
    # patterns (1-based)
    "an": (lambda p: patterns.getPatternName(p), lambda p, v: patterns.setPatternName(p, v), "pattern {0} name"),
    "ac": (lambda p: patterns.getPatternColor(p), lambda p, v: patterns.setPatternColor(p, v), "pattern {0} color"),
    # playlist tracks (1-based)
    "ln": (lambda i: playlist.getTrackName(i), lambda i, v: playlist.setTrackName(i, v), "playlist {0} name"),
    "lc": (lambda i: playlist.getTrackColor(i), lambda i, v: playlist.setTrackColor(i, v), "playlist {0} color"),
    "lu": (lambda i: int(playlist.isTrackMuted(i)), lambda i, v: playlist.muteTrack(i, 1 if v else 0), "playlist {0} mute"),
}


def kstr(kind, *a):
    return kind if not a else kind + ":" + ":".join(str(x) for x in a)


def kparse(k):
    parts = k.split(":")
    return parts[0], tuple(int(x) for x in parts[1:])


def read(k):
    kind, a = kparse(k)
    return K[kind][0](*a)

# ---------------------------------------------------------------- state

class S:
    sock = None
    connected = False
    rbuf = bytearray()
    wbuf = bytearray()
    last_try = 0.0
    port_i = 0
    advance = False
    connected_at = 0.0
    outbox = []
    cache = {}
    supp = {}
    remote_names = {}
    keys = []
    ki = 0
    prio = []
    pi = 0
    last_rebuild = 0.0
    pattern = -1
    loading = False
    inq = []           # incoming ops waiting to be applied
    out = []           # local changes for this tick
    struct_sig = None
    title = ""
    last_status = 0.0
    last_hint_from = ""
    was_playing = False
    undo_last = None
    note_read_at = 0.0
    pr_pending = None        # (tok, p, c, name, deadline)
    pr_sync = None           # does runPRScript run synchronously? (probed)
    notes_seen = {}          # (p, c) -> notes list last sent/applied
    last_win = ""


# ---------------------------------------------------------------- key lists

def plugin_params(idx, slot, glob):
    try:
        n = plugins.getParamCount(idx, slot, glob)
    except Exception:
        return 0
    return min(n, MAX_PARAMS)


def rebuild():
    S.last_rebuild = time.perf_counter()
    nmix = mixer.trackCount() - 1          # skip "current" track
    nch = channels.channelCount(True)
    chp = []
    for c in range(nch):
        nm = _plug_name(c, -1, True)
        chp.append((nm, plugin_params(c, -1, True) if nm else 0))
    fxp = []
    for t in range(nmix):
        for s in range(10):
            nm = _plug_name(t, s, False)
            if nm:
                fxp.append((t, s, nm, plugin_params(t, s, False)))
    p = patterns.patternNumber()
    steps = max(16, min(GRID_MAX, patterns.getPatternLength(p) * 4))
    full = (nmix, nch, tuple(chp), tuple(fxp), patterns.patternCount(),
            playlist.trackCount(), p, steps)
    if full == getattr(S, "full_sig", None):
        return
    S.full_sig = full
    names = [n for n, _ in chp] + [f[2] for f in fxp]
    keys = ["bpm", "lm", "chs"]
    for t in range(nmix):
        keys += [kstr(x, t) for x in ("mn", "mc", "mv", "mp", "ms", "mm", "mx", "ma")]
        for b in range(3):
            keys += [kstr("eg", t, b), kstr("ef", t, b), kstr("eb", t, b)]
    for c in range(nch):
        keys += [kstr(x, c) for x in ("cn", "cc", "cv", "cp", "ci", "cm", "cf", "nc")]
        keys += [kstr("pc", c, i) for i in range(chp[c][1])]
    for t in range(nmix):
        keys += [kstr("nf", t, s) for s in range(10)]
    for t, s, nm, cnt in fxp:
        keys += [kstr("pf", t, s, i) for i in range(cnt)]
    for q in range(1, patterns.patternCount() + 1):
        keys += [kstr("an", q), kstr("ac", q)]
    for i in range(1, playlist.trackCount() + 1):
        keys += [kstr("ln", i), kstr("lc", i), kstr("lu", i)]
    for c in range(nch):
        keys += [kstr("g", p, c, s) for s in range(steps)]
    for a in range(nmix):
        keys += [kstr("mr", a, b) for b in range(nmix) if b != a]
    S.keys = keys
    S.ki = 0 if S.ki >= len(keys) else S.ki
    S.pattern = p
    sig = (nch, nmix, tuple(names))
    if S.struct_sig is not None and sig != S.struct_sig:
        send({"t": "struct", "live": HAVE_MCP})
    S.struct_sig = sig


def focus_keys():
    keys = ["tp", "rec", "bpm"]
    try:
        fx = mixer.getActiveEffectIndex()
    except Exception:
        fx = None
    if fx:
        t, s = fx
        if _plug_name(t, s, False):
            keys += [kstr("pf", t, s, i) for i in range(plugin_params(t, s, False))]
    else:
        c = channels.selectedChannel(False, 0, True)
        if c >= 0 and _plug_name(c, -1, True):
            keys += [kstr("pc", c, i) for i in range(plugin_params(c, -1, True))]
    t = mixer.trackNumber()
    keys += [kstr(x, t) for x in ("mv", "mp", "ms", "mm")]
    return keys


# ---------------------------------------------------------------- scanning

def check(k, now):
    try:
        v = read(k)
    except Exception:
        return
    old = S.cache.get(k, None)
    if old is None and k not in S.cache:
        S.cache[k] = v                       # first sight: baseline, silent
        return
    if v == old:
        return
    S.cache[k] = v
    if S.supp.get(k, 0) > now:
        return                               # our own remote write settling
    S.out.append([k, v])                     # (song position / playhead is never synced)


def scan():
    now = time.perf_counter()
    if now - S.last_rebuild > REBUILD_EVERY or patterns.patternNumber() != S.pattern:
        rebuild()
        S.prio = focus_keys()
    # priority lane
    end = now + PRIO_BUDGET
    n = len(S.prio)
    i = 0
    while n and i < n and time.perf_counter() < end:
        S.pi %= n
        check(S.prio[S.pi], now)
        S.pi += 1
        i += 1
    if S.pi >= n:
        S.prio = focus_keys()
        S.pi = 0
    # general lane
    end = time.perf_counter() + SCAN_BUDGET
    n = len(S.keys)
    i = 0
    while n and i < n and time.perf_counter() < end:
        if S.ki >= n:
            S.ki = 0
        check(S.keys[S.ki], now)
        S.ki += 1
        i += 1


def full_dump():
    if not S.keys:
        rebuild()
    ops = []
    for k in S.keys:                         # no tp/rec: joining must not start playback
        try:
            v = read(k)
        except Exception:
            continue
        S.cache[k] = v
        ops.append([k, v])
    return ops


# ---------------------------------------------------------------- applying

def apply_one(k, v, now):
    if k == "tpos":
        return None                          # playhead is not synced
    kind, a = kparse(k)
    spec = K.get(kind)
    if not spec:
        return None
    if kind == "nc":
        S.remote_names[k] = v
        return None
    if kind == "nf":
        S.remote_names[k] = v
        return apply_fx(a[0], a[1], v, k, now)
    if kind == "chs":
        return apply_rack(v, now)
    if kind == "pc":
        rn = S.remote_names.get(kstr("nc", a[0]))
        if rn is not None and rn != _plug_name(a[0], -1, True):
            return None
    elif kind == "pf":
        rn = S.remote_names.get(kstr("nf", a[0], a[1]))
        if rn is not None and rn != _plug_name(a[0], a[1], False):
            return None
    try:
        cur = spec[0](*a)
    except Exception:
        return None                          # index doesn't exist here
    if cur is not None and cur == v:
        S.cache[k] = cur
        return None
    S.supp[k] = now + SUPPRESS
    try:
        spec[1](*(a + (v,)))
    except Exception as e:
        log("FLLink: apply failed", k, e)
        return None
    try:
        got = spec[0](*a)
    except Exception:
        got = None
    S.cache[k] = v if got is None else got
    if kind == "mr":
        mixer.afterRoutingChanged()
    return spec[2].format(*a) if spec[2] else None


def undo_state():
    try:
        return (general.getUndoHistoryCount(), general.getUndoHistoryPos(), general.getUndoLevelHint())
    except Exception:
        return None


def rebaseline():
    S.undo_last = undo_state()


def focused_win():
    for name, w in (("piano roll", W_PROLL), ("playlist", W_PLAYLIST), ("mixer", W_MIXER), ("channel rack", W_RACK)):
        try:
            if ui.getFocused(w):
                return name
        except Exception:
            pass
    try:
        return ui.getFocusedFormCaption() or ""
    except Exception:
        return ""


def apply_fx(t, s, name, k, now):
    try:
        cur = _plug_name(t, s, False)
    except Exception:
        return None
    if cur == name:
        S.cache[k] = cur
        return None
    if not HAVE_MCP:
        send({"t": "pull", "why": "effect '%s' on mixer %d slot %d" % (name, t, s + 1)})
        return None
    S.supp[k] = now + SUPPRESS
    try:
        ilmcp.addEffect(name, t, s)          # '' removes
    except Exception as e:
        log("FLLink: addEffect failed", name, e)
    got = _plug_name(t, s, False)
    S.cache[k] = got
    rebaseline()
    if got != name:
        send({"t": "pull", "why": "effect '%s' on mixer %d slot %d" % (name, t, s + 1)})
        return None
    return ("removed effect" if not name else "added %s" % name) + " mixer %d slot %d" % (t, s + 1)


def apply_rack(remote, now):
    if not HAVE_MCP:
        return None
    local = _rack_list()
    if remote == local:
        S.cache["chs"] = local
        return None
    S.supp["chs"] = now + SUPPRESS * 3
    what = None
    try:
        if len(remote) > len(local) and remote[:len(local)] == local:
            for name in remote[len(local):]:
                if name.startswith("~"):
                    break                    # sampler/audio channel: comes with the project push
                ilmcp.addChannel(name)
            what = "added channel " + ", ".join(remote[len(local):])
        elif len(remote) == len(local) - 1:
            i = next((i for i in range(len(remote)) if remote[i] != local[i]), len(remote))
            ilmcp.removeChannel(i)
            what = "removed channel %d" % (i + 1)
    except Exception as e:
        log("FLLink: rack change failed:", repr(e))
    got = _rack_list()
    if got != remote:
        log("FLLink: channel rack still differs. here:", got, "remote:", remote)
    S.cache["chs"] = got
    S.full_sig = None
    rebaseline()
    if got != remote:
        send({"t": "pull", "why": "channel rack differs"})
        return None
    return what


def _run_pr(src_tpl, path, tok):
    ilmcp.runPRScript(src_tpl % {"path": path, "tok": tok})


def _read_result(tok):
    try:
        with open(RPATH) as fh:
            d = json.load(fh)
    except Exception:
        return None
    return d if d.get("tok") == tok else None


def probe_pr_sync():
    tok = "%08x" % random.getrandbits(32)
    _run_pr(READER_SRC, RPATH, tok)
    S.pr_sync = _read_result(tok) is not None
    log("FLLink: runPRScript synchronous =", S.pr_sync)


def start_note_read(now):
    S.note_read_at = 0.0
    if not HAVE_MCP or S.pr_pending:
        return
    try:
        if not ui.getVisible(W_PROLL):
            return
        c = channels.selectedChannel(False, 0, True)
        p = patterns.patternNumber()
        name = channels.getChannelName(c, True)
        cap = (ui.getFocusedFormCaption() or "").lower()
        if "piano roll" in cap and name.lower() not in cap:
            return                           # piano roll shows another channel: unsafe
        os.makedirs(TMP, exist_ok=True)
        tok = "%08x" % random.getrandbits(32)
        S.pr_pending = (tok, p, c, name, now + 2.0)
        _run_pr(READER_SRC, RPATH, tok)
    except Exception as e:
        log("FLLink: note read failed", e)
        S.pr_pending = None
    rebaseline()
    finish_note_read(now, first=True)


def finish_note_read(now, first=False):
    if not S.pr_pending:
        return
    tok, p, c, name, deadline = S.pr_pending
    d = _read_result(tok)
    if d is None:
        if first and S.pr_sync is None:
            S.pr_sync = False
        if now > deadline:
            S.pr_pending = None
        return
    if first and S.pr_sync is None:
        S.pr_sync = True
    S.pr_pending = None
    if not d.get("full"):
        S.note_read_at = now + 1.0           # only a selection came back; retry later
        return
    notes = d["notes"]
    if S.notes_seen.get((p, c)) != notes:
        S.notes_seen[(p, c)] = notes
        send({"t": "notes", "p": p, "c": c, "name": name, "n": notes})


def apply_notes(m):
    p, c, notes = int(m["p"]), int(m["c"]), m["n"]
    if not HAVE_MCP or c >= channels.channelCount(True) or p < 1:
        return None
    if S.notes_seen.get((p, c)) == notes:
        return None
    os.makedirs(TMP, exist_ok=True)
    with open(WPATH, "w") as fh:
        json.dump({"notes": notes}, fh)
    prev_pat = patterns.patternNumber()
    prev_ch = channels.selectedChannel(False, 0, True)
    pr_vis = ui.getVisible(W_PROLL)
    prev_focus = next((w for w in (W_PROLL, W_PLAYLIST, W_MIXER, W_RACK) if ui.getFocused(w)), None)
    ok = False
    try:
        if p != prev_pat:
            patterns.jumpToPattern(p)
        channels.selectOneChannel(c, True)
        if pr_vis:
            ui.hideWindow(W_PROLL)
        ui.showWindow(W_PROLL)
        if S.pr_sync is None:
            probe_pr_sync()
        if S.pr_sync:
            _run_pr(WRITER_SRC, WPATH, "")
            ok = True
    finally:
        try:
            if prev_ch >= 0:
                channels.selectOneChannel(prev_ch, True)
            ui.hideWindow(W_PROLL)
            if pr_vis:
                ui.showWindow(W_PROLL)
            if p != prev_pat:
                patterns.jumpToPattern(prev_pat)
            if prev_focus is not None:
                ui.setFocused(prev_focus)
        except Exception:
            pass
        rebaseline()
    if not ok:
        send({"t": "pull", "why": "piano roll scripts not usable here"})
        return None
    S.notes_seen[(p, c)] = notes
    return "notes: %s, pattern %d (%d notes)" % (m.get("name") or c, p, len(notes))


def watch_undo(now):
    st = undo_state()
    if st is None or st == S.undo_last:
        return
    first = S.undo_last is None
    S.undo_last = st
    if first:
        return
    win = focused_win()
    send({"t": "evt", "hint": st[2], "win": win})
    if win == "piano roll":
        S.note_read_at = now + 0.25
    elif win == "playlist" or "event" in win.lower() or "automation" in str(st[2]).lower():
        send({"t": "needpush", "why": st[2]})


def selftest():
    r = {"t": "selftest", "ilmcp": HAVE_MCP, "fl": ui.getVersion(4),
         "fns": [f for f in dir(ilmcp) if not f.startswith("_")] if ilmcp else [],
         "undo_before": undo_state(), "win": focused_win()}
    try:
        r["caption"] = ui.getFocusedFormCaption()
    except Exception as e:
        r["caption"] = repr(e)
    if HAVE_MCP:
        vis = ui.getVisible(W_PROLL)
        try:
            ui.showWindow(W_PROLL)
            os.makedirs(TMP, exist_ok=True)
            tok = "%08x" % random.getrandbits(32)
            _run_pr(READER_SRC, RPATH, tok)
            d = _read_result(tok)
            r["pr_sync"] = d is not None
            if d is not None:
                S.pr_sync = True
                r["pr_notes"] = len(d["notes"])
                r["pr_full"] = d["full"]
            r["pr_caption"] = ui.getFocusedFormCaption()
        except Exception as e:
            r["pr_error"] = repr(e)
        if not vis:
            ui.hideWindow(W_PROLL)
        r["undo_after"] = undo_state()
    rebaseline()
    send(r)


def apply_pending():
    if not S.inq:
        return
    now = time.perf_counter()
    end = now + APPLY_BUDGET
    last = None
    n = 0
    while S.inq and time.perf_counter() < end:
        who, k, v = S.inq.pop(0)
        if k == "__notes":
            what = apply_notes(v)
        else:
            what = apply_one(k, v, now)
        if what:
            last = (who, what)
        n += 1
    rebaseline()
    if last and last[0]:
        ui.setHintMsg("FLLink  %s: %s" % last)


# ---------------------------------------------------------------- socket

def send(msg):
    if not S.connected:
        return
    if EXTERNAL:
        S.outbox.append(json.dumps(msg, separators=(",", ":")))
        return
    data = json.dumps(msg, separators=(",", ":")).encode("utf-8")
    S.wbuf += struct.pack(">I", len(data)) + data


def drop(reason, advance=False):
    if S.connected is None and getattr(S, "tries", 0) <= 4:
        log("FLLink: connect failed:", reason)
    if S.connected and time.perf_counter() - S.connected_at < 3.0:
        advance = True                       # hub hung up right away: it's busy
    if advance or S.advance:
        S.port_i = (S.port_i + 1) % len(HUB_PORTS)
    S.advance = False
    was = S.connected
    if S.sock:
        try:
            S.sock.close()
        except Exception:
            pass
    if was:
        log("FLLink: hub disconnected (%s)" % reason)
        ui.setHintMsg("FLLink: hub disconnected")
    S.sock = None
    S.connected = False
    S.rbuf = bytearray()
    S.wbuf = bytearray()


def try_connect():
    now = time.perf_counter()
    if now - S.last_try < 2.0:
        return
    S.last_try = now
    S.tries = getattr(S, "tries", 0) + 1
    if S.tries <= 4 or S.tries % 30 == 0:
        log("FLLink: connect attempt", S.tries, "port", HUB_PORTS[S.port_i % len(HUB_PORTS)])
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.setblocking(False)
    try:
        s.connect(("127.0.0.1", HUB_PORTS[S.port_i % len(HUB_PORTS)]))
    except (BlockingIOError, OSError):
        pass
    S.sock = s
    S.connected = None                       # connecting


def pump():
    if EXTERNAL:
        return
    if S.sock is None:
        try_connect()
        return
    if S.connected is None:                  # finish non-blocking connect
        try:
            _, w, x = select.select([], [S.sock], [S.sock], 0)
        except OSError as e:
            drop(e)
            return
        err = S.sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
        if x or err:
            drop("connect err %s" % err, advance=True)
            return
        if not w:
            if time.perf_counter() - S.last_try > 1.5:
                drop("timeout", advance=True)
            return
        if True:
            S.connected = True
            S.connected_at = time.perf_counter()
            log("FLLink: connected to hub on port %d" % HUB_PORTS[S.port_i % len(HUB_PORTS)])
            ui.setHintMsg("FLLink: connected to hub")
            S.title = ui.getProgTitle()
            send({"t": "hello", "fl": ui.getVersion(4), "title": S.title, "ilmcp": HAVE_MCP})
        return
    # write
    while S.wbuf:
        try:
            n = S.sock.send(S.wbuf[:65536])
        except BlockingIOError:
            break
        except OSError as e:
            drop(e)
            return
        del S.wbuf[:n]
    # read
    while True:
        try:
            chunk = S.sock.recv(262144)
        except BlockingIOError:
            break
        except OSError as e:
            drop(e)
            return
        if not chunk:
            drop("closed")
            return
        S.rbuf += chunk
    while len(S.rbuf) >= 4:
        ln = struct.unpack(">I", S.rbuf[:4])[0]
        if len(S.rbuf) < 4 + ln:
            break
        raw = bytes(S.rbuf[4:4 + ln])
        del S.rbuf[:4 + ln]
        try:
            handle(json.loads(raw.decode("utf-8")))
        except Exception as e:
            log("FLLink: bad message", e)


def handle(m):
    t = m.get("t")
    if t == "__connected":                   # EXTERNAL: core opened the hub socket
        S.connected = True
        S.title = ui.getProgTitle()
        send({"t": "hello", "fl": ui.getVersion(4), "title": S.title, "ilmcp": HAVE_MCP})
    elif t == "__disconnected":
        S.connected = False
    elif t == "busy":
        S.advance = True
    elif t == "ops":
        who = m.get("from", "")
        for k, v in m.get("ops", []):
            S.inq.append((who, k, v))
    elif t == "notes":
        S.inq.append((m.get("from", ""), "__notes", m))
    elif t == "selftest":
        selftest()
    elif t == "dump_req":
        send({"t": "dump", "to": m.get("to"), "ops": full_dump()})
    elif t == "save":
        transport.globalTransport(midi.FPT_Save, 1)
    elif t == "hint":
        ui.setHintMsg("FLLink: " + str(m.get("msg", "")))
    elif t == "ping":
        send({"t": "pong"})


# ---------------------------------------------------------------- callbacks

def OnInit():
    log("FLLink: loaded. Looking for FLLink Hub on ports %s" % HUB_PORTS)


def OnDeInit():
    drop("deinit")


def OnProjectLoad(status):
    if status == midi.PL_Start:
        S.loading = True
        S.inq = []
    else:
        S.loading = False
        S.cache = {}
        S.supp = {}
        S.remote_names = {}
        S.notes_seen = {}
        S.undo_last = None
        S.struct_sig = None
        S.full_sig = None
        S.last_rebuild = 0.0
        S.title = ui.getProgTitle()
        send({"t": "loaded", "ok": status == midi.PL_LoadOk, "title": S.title})


# FL 26 gives controller scripts no timer (OnIdle/OnRefresh don't fire), so the Hub
# streams a clock into the FLLink MIDI port: CC 119 on MIDI channel 16. Every MIDI
# callback runs one tick of the sync loop.
CLOCK_STATUS = 0xBF
CLOCK_CC = 119
_hooks = set()


def _hook(name):
    if name not in _hooks:
        _hooks.add(name)
        log("FLLink: callback alive:", name)


def _is_clock(event):
    try:
        return event.status == CLOCK_STATUS and event.data1 == CLOCK_CC
    except Exception:
        return False


def OnMidiIn(event):
    _hook("OnMidiIn")
    if _is_clock(event):
        event.handled = True
        tick()


def OnMidiMsg(event):
    _hook("OnMidiMsg")
    if _is_clock(event):
        event.handled = True
        tick()


def OnSysEx(event):
    _hook("OnSysEx")
    event.handled = True
    tick()


def OnRefresh(flags):
    _hook("OnRefresh")
    tick()


def OnIdle():
    _hook("OnIdle")
    tick()


_last_tick = [0.0]


def tick():
    now0 = time.perf_counter()
    if now0 - _last_tick[0] < 0.012:         # several clocks may arrive at once
        return
    _last_tick[0] = now0
    try:
        pump()
        if S.loading or ui.isClosing():
            return
        apply_pending()
        playing = transport.isPlaying()
        if S.was_playing and not playing and transport.isRecording():
            send({"t": "take"})              # playback stopped in record mode = take done
        S.was_playing = playing
        now = time.perf_counter()
        finish_note_read(now)
        watch_undo(now)
        if S.note_read_at and now >= S.note_read_at:
            start_note_read(now)
        scan()
        if S.out and S.connected:
            send({"t": "ops", "ops": S.out})
        S.out = []
        if S.connected and now - S.last_status > 2.0:
            S.last_status = now
            title = ui.getProgTitle()
            if title != S.title:
                if EXTERNAL:
                    OnProjectLoad(midi.PL_LoadOk)    # resets caches + tells the hub
                else:
                    S.title = title
                    send({"t": "status", "title": title})
    except Exception as e:
        S.idle_errs = getattr(S, "idle_errs", 0) + 1
        if S.idle_errs <= 5:
            import traceback
            log("FLLink: idle error", repr(e), traceback.format_exc())
