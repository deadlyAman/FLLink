"""
FLLink Hub - connects FL Studio sessions over the network.

* Talks to the FLLink MIDI script inside FL Studio on 127.0.0.1:47801.
* Host mode: listens for collaborators (TCP 47800). Join mode: connects to a host.
* Live edits (mixer, channels, plugin params, step seq, tempo, ...) relay instantly.
* Project files (+ referenced samples) are pushed on save, so notes / playlist /
  new plugins reach everyone; receivers reopen the project and get a live-state dump.
"""
import glob
import hashlib
import hmac
import json
import os
import queue
import re
import secrets
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
import winreg

import tkinter as tk
from tkinter import filedialog, messagebox, ttk

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import flpfile  # noqa: E402
import tunnel  # noqa: E402

PROTO = 1
SCRIPT_PORT = 47801
DEFAULT_PORT = 47800
CHUNK = 256 * 1024
MAX_JSON = 64 * 1024 * 1024
MAX_FILE = 8 * 1024 * 1024 * 1024
TRANSPORT_KEYS = {"tp", "tpos", "lm", "rec"}
APPDIR = os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")), "FLLink")
WORKDIR = os.path.join(os.path.expanduser("~"), "Documents", "FLLink")

def _arg(name, default=None):
    if name in sys.argv:
        i = sys.argv.index(name)
        return sys.argv[i + 1] if i + 1 < len(sys.argv) and not sys.argv[i + 1].startswith("--") else True
    return default


PROFILE = str(_arg("--profile", "1"))
_SUFFIX = "" if PROFILE == "1" else "-" + re.sub(r"[^\w]", "", PROFILE)
CFG_PATH = os.path.join(APPDIR, "hub%s.json" % _SUFFIX)
LOG_PATH = os.path.join(APPDIR, "hub%s.log" % _SUFFIX)

LABELS = {
    "bpm": "Tempo", "tp": "Play/stop", "tpos": "Song position", "lm": "Pattern/song mode", "rec": "Record",
    "chs": "Channel rack",
    "mn": "Mixer {0} name", "mc": "Mixer {0} color", "mv": "Mixer {0} volume", "mp": "Mixer {0} pan",
    "ms": "Mixer {0} stereo sep", "mm": "Mixer {0} mute", "mx": "Mixer {0} FX on/off", "ma": "Mixer {0} arm",
    "eg": "Mixer {0} EQ band {1} gain", "ef": "Mixer {0} EQ band {1} freq", "eb": "Mixer {0} EQ band {1} width",
    "mr": "Route {0} -> {1}",
    "cn": "Channel {0} name", "cc": "Channel {0} color", "cv": "Channel {0} volume", "cp": "Channel {0} pan",
    "ci": "Channel {0} pitch", "cm": "Channel {0} mute", "cf": "Channel {0} -> mixer",
    "g": "Step {2}, channel {1}, pattern {0}", "nc": "Channel {0} plugin", "nf": "Mixer {0} slot {1} plugin",
    "pc": "Channel {0} plugin param {1}", "pf": "Mixer {0} slot {1} param {2}",
    "an": "Pattern {0} name", "ac": "Pattern {0} color",
    "ln": "Playlist track {0} name", "lc": "Playlist track {0} color", "lu": "Playlist track {0} mute",
}


def describe_op(k, v):
    parts = k.split(":")
    try:
        a = [int(x) for x in parts[1:]]
        if parts[0] == "nf":
            a[1] += 1
        label = LABELS.get(parts[0], k).format(*a)
    except (ValueError, IndexError):
        label = k
    if isinstance(v, float):
        val = "%.3f" % v
    elif isinstance(v, list):
        val = "%d items" % len(v)
    else:
        val = str(v)
    return label, val
J, B = 0, 1  # frame kinds


def fl_running():
    try:
        out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq FL64.exe", "/NH"], capture_output=True, text=True,
                             creationflags=0x08000000).stdout
        return "FL64.exe" in out
    except OSError:
        return False


def file_hash(path):
    h = hashlib.sha1()
    try:
        with open(path, "rb") as f:
            for b in iter(lambda: f.read(1 << 20), b""):
                h.update(b)
    except OSError:
        return None
    return h.hexdigest()


def safe_name(name):
    name = os.path.basename(str(name)).strip() or "file"
    return re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name)[:180]


def recv_exact(sock, n):
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(min(n - len(buf), 1 << 20))
        if not chunk:
            raise ConnectionError("closed")
        buf += chunk
    return bytes(buf)


class Conn:
    """Framed socket. peer framing: >IB (len, kind). script framing: >I json."""

    def __init__(self, sock, script=False):
        self.sock = sock
        self.script = script
        self.lock = threading.Lock()
        self.alive = True
        self.id = None
        self.name = "?"
        self.authed = False
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)

    def _send(self, data):
        with self.lock:
            self.sock.sendall(data)

    def send_json(self, obj):
        data = json.dumps(obj, separators=(",", ":")).encode("utf-8")
        try:
            if self.script:
                self._send(struct.pack(">I", len(data)) + data)
            else:
                self._send(struct.pack(">IB", len(data), J) + data)
        except OSError:
            self.close()

    def send_bin(self, payload):
        try:
            self._send(struct.pack(">IB", len(payload), B) + payload)
        except OSError:
            self.close()

    def read(self):
        if self.script:
            n = struct.unpack(">I", recv_exact(self.sock, 4))[0]
            kind = J
        else:
            n, kind = struct.unpack(">IB", recv_exact(self.sock, 5))
        if n > (MAX_JSON if (self.authed or self.script) else 65536):
            raise ConnectionError("frame too large")
        return kind, recv_exact(self.sock, n)

    def close(self):
        self.alive = False
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


# ------------------------------------------------------------------ MIDI clock
# FL 26 controller scripts get no timer callback; the script runs one sync tick per
# MIDI message it receives. We stream CC 119 on channel 16 into the "FLLink" port.
import ctypes
from ctypes import wintypes


class _MIDIOUTCAPSW(ctypes.Structure):
    _fields_ = [("wMid", wintypes.WORD), ("wPid", wintypes.WORD), ("vDriverVersion", wintypes.UINT),
                ("szPname", wintypes.WCHAR * 32), ("wTechnology", wintypes.WORD), ("wVoices", wintypes.WORD),
                ("wNotes", wintypes.WORD), ("wChannelMask", wintypes.WORD), ("dwSupport", wintypes.DWORD)]


def midi_out_names():
    w = ctypes.WinDLL("winmm")
    out = []
    for i in range(w.midiOutGetNumDevs()):
        c = _MIDIOUTCAPSW()
        if w.midiOutGetDevCapsW(i, ctypes.byref(c), ctypes.sizeof(c)) == 0:
            out.append(c.szPname)
    return out


class MidiClock:
    PORT = "FLLink"
    INTERVAL = 0.02

    def __init__(self, core):
        self.core = core
        self.w = ctypes.WinDLL("winmm")

    def run(self):
        warned = False
        while self.core.running:
            names = midi_out_names()
            if self.PORT not in names:
                if not warned:
                    self.core.log("MIDI port '%s' not found (is loopMIDI running?) - FL can't tick" % self.PORT)
                    warned = True
                time.sleep(3)
                continue
            h = wintypes.HANDLE()
            if self.w.midiOutOpen(ctypes.byref(h), names.index(self.PORT), 0, 0, 0) != 0:
                time.sleep(3)
                continue
            self.core.log("MIDI clock running on '%s'" % self.PORT)
            warned = False
            v = 0
            try:
                while self.core.running:
                    v ^= 1
                    msg = 0xBF | (119 << 8) | (v << 16)
                    if self.w.midiOutShortMsg(h, msg) != 0:
                        break
                    time.sleep(self.INTERVAL)
            finally:
                self.w.midiOutReset(h)
                self.w.midiOutClose(h)
            time.sleep(1)


# ------------------------------------------------------------------ helpers

def fl_registry_root():
    best = None
    try:
        k = winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Image-Line")
        i = 0
        while True:
            try:
                sub = winreg.EnumKey(k, i)
            except OSError:
                break
            i += 1
            m = re.match(r"FL Studio (\d+)$", sub)
            if m and (best is None or int(m.group(1)) > best[0]):
                best = (int(m.group(1)), sub)
    except OSError:
        pass
    return best[1] if best else None


def mru_latest():
    root = fl_registry_root()
    if not root:
        return None
    try:
        k = winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Software\\Image-Line\\%s\\MRU" % root)
        p = winreg.QueryValueEx(k, "0")[0]
        return p if os.path.isfile(p) else None
    except OSError:
        return None


def find_fl_exe():
    cands = glob.glob(r"C:\Program Files\Image-Line\FL Studio*\FL64.exe")
    return sorted(cands)[-1] if cands else None


_hash_cache = {}


def content_hash(path):
    """Stable across machines: name + size + head/tail bytes."""
    st = os.stat(path)
    key = (path, st.st_size, st.st_mtime_ns)
    if key in _hash_cache:
        return _hash_cache[key]
    h = hashlib.sha1()
    h.update(os.path.basename(path).lower().encode("utf-8"))
    h.update(str(st.st_size).encode())
    with open(path, "rb") as f:
        h.update(f.read(65536))
        if st.st_size > 131072:
            f.seek(-65536, os.SEEK_END)
            h.update(f.read(65536))
    d = h.hexdigest()
    _hash_cache[key] = d
    return d


def local_ips():
    ips = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    except OSError:
        pass
    return sorted(ip for ip in ips if not ip.startswith("127."))


# ------------------------------------------------------------------ core

class Core:
    def __init__(self, cfg, ui_q):
        self.cfg = cfg
        self.ui_q = ui_q
        self.lock = threading.RLock()
        self.running = False
        self.role = cfg["role"]
        self.my_id = 0 if self.role == "host" else None
        self.next_id = 1
        self.peers = {}             # host: id -> Conn
        self.host = None            # join: Conn to host
        self.script = None
        self.listener = None
        self.script_listener = None
        self.tunnel = None
        self.gproxy = None
        self.project = cfg.get("project") or None
        self.known = {}             # path -> (mtime_ns, size) we already know about
        self.routes = {}            # fid -> (targets [Conn], local bool)
        self.incoming = {}          # fid -> dict
        self.pending = None         # project waiting for samples
        self.dump_src = None
        self.sample_src = {}        # hash -> local path (our own originals)
        self.store = {}             # hash -> path (received samples)
        self.fl_title = ""
        self.last_struct_save = 0.0
        self.ops_in = 0
        self.ops_out = 0
        self.peer_names = []
        self.last_src = None        # peer that sent us the latest live change
        self.force_push = False
        self.arr_due = 0.0
        # each hub profile gets its own folder (one-PC test: two hubs must not share files)
        self.workdir = cfg.get("_workdir") or WORKDIR
        self.quiet_until = 0.0
        self.pending_open = None
        self.project_confirmed = False   # FL told us (this session) which file it has open      # ignore edits/saves right after a project was opened/received
        self.synced_hash = {}       # path -> content hash last received or pushed (no-op pushes are skipped)
        self.fl_ilmcp = None
        self.script_port = int(cfg.get("script_port", SCRIPT_PORT))
        os.makedirs(self.workdir, exist_ok=True)
        self._index_store()

    # ---- ui
    def log(self, msg):
        line = time.strftime("%H:%M:%S ") + msg
        self.ui_q.put(("log", line))
        try:
            os.makedirs(APPDIR, exist_ok=True)
            with open(self.cfg.get("_log_path") or LOG_PATH, "a", encoding="utf-8") as f:
                f.write(time.strftime("%Y-%m-%d ") + line + "\n")
        except OSError:
            pass

    def event(self, who, kind, text, key=None, value=""):
        self.ui_q.put(("evt", (time.strftime("%H:%M:%S"), who, kind, text, value, key)))

    def _has_peers(self):
        with self.lock:
            return bool(self.peers) if self.role == "host" else bool(self.host and self.host.authed)

    def push_status(self):
        with self.lock:
            if self.role == "host":
                names = [self.cfg["name"] + " (you, host)"] + [c.name for c in self.peers.values() if c.authed]
            else:
                names = self.peer_names
            st = {
                "fl": self.script is not None and self.script.alive,
                "net": self.role == "host" or (self.host is not None and self.host.alive and self.host.authed),
                "peers": names,
                "project": self.project or "",
                "saved": bool(self.project and os.path.isfile(self.project)),
                "ops": (self.ops_out, self.ops_in),
            }
        self.ui_q.put(("status", st))

    # ---- lifecycle
    def start(self):
        self.running = True
        threading.Thread(target=self._script_server, daemon=True).start()
        threading.Thread(target=self._watcher, daemon=True).start()
        if self.cfg.get("midi_clock"):        # only for the old MIDI-script mode
            threading.Thread(target=MidiClock(self).run, daemon=True).start()
        if self.role == "host":
            threading.Thread(target=self._host_server, daemon=True).start()
        else:
            threading.Thread(target=self._join_loop, daemon=True).start()
        self.push_status()

    def stop(self):
        self.running = False
        for t in (self.tunnel, self.gproxy):
            if t:
                t.stop()
        for s in (self.listener, self.script_listener):
            if s:
                try:
                    s.close()
                except OSError:
                    pass
        with self.lock:
            conns = list(self.peers.values()) + [c for c in (self.host, self.script) if c]
        for c in conns:
            c.close()
        self.push_status()

    # ---- script side
    def _script_server(self):
        s = socket.socket()
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("127.0.0.1", self.script_port))
        except OSError as e:
            self.log("Can't open script port %d: %s (another hub running?)" % (self.script_port, e))
            return
        s.listen(2)
        self.script_listener = s
        while self.running:
            try:
                sock, _ = s.accept()
            except OSError:
                break
            c = Conn(sock, script=True)
            with self.lock:
                busy = self.script is not None and self.script.alive
                if not busy:
                    self.script = c
            if busy:                         # another FL copy already uses this hub
                c.send_json({"t": "busy"})
                threading.Timer(0.5, c.close).start()
                continue
            self.log("FL Studio connected")
            self.push_status()
            threading.Thread(target=self._script_reader, args=(c,), daemon=True).start()

    def _script_reader(self, c):
        try:
            while self.running and c.alive:
                _, raw = c.read()
                self._on_script(json.loads(raw.decode("utf-8")))
        except (OSError, ConnectionError, ValueError):
            pass
        c.close()
        with self.lock:
            if self.script is c:
                self.script = None
        self.log("FL Studio disconnected")
        self.push_status()

    def script_send(self, obj):
        c = self.script
        if c and c.alive:
            c.send_json(obj)

    def _filter(self, ops):
        if self.cfg.get("sync_transport", True):
            return ops
        return [o for o in ops if o[0] not in TRANSPORT_KEYS]

    def _filter_in(self, ops):
        ops = self._filter(ops)
        if self.cfg.get("record_here", True):
            return ops
        return [o for o in ops if o[0] != "rec"]

    def _on_script(self, m):
        t = m.get("t")
        me = self.cfg["name"]
        if t == "ops":
            ops = self._filter(m.get("ops", []))
            for k, v in ops:
                label, val = describe_op(k, v)
                self.event(me, "live", label, key=(me, k), value=val)
            if ops:
                self.ops_out += len(ops)
                self.net_send({"t": "ops", "ops": ops, "from": self.cfg["name"]})
                self.push_status()
        elif t == "dump":
            ops = self._filter(m.get("ops", []))
            self.log("Sending live state (%d values) to peer %s" % (len(ops), m.get("to")))
            self.net_send({"t": "ops", "ops": ops, "from": self.cfg["name"], "dump": True}, dst=m.get("to"))
        elif t in ("hello", "status"):
            self.fl_title = m.get("title", "")
            if t == "hello" and self.pending_open:
                p, self.pending_open = self.pending_open, None
                self.open_project(p, self.dump_src)
            if t == "hello":
                self.fl_ilmcp = m.get("ilmcp")
                self.log("FL %s - live notes/channels/effects: %s" % (
                    m.get("fl", "?"), "available" if self.fl_ilmcp else "not available (save-push fallback)"))
            self._detect_project()
        elif t == "log":
            self.log("FL: " + str(m.get("msg", ""))[:500])
        elif t == "flp":                     # FL opened/saved a project file (from fllink_core.dll)
            p = os.path.normpath(str(m.get("path", "")))
            if p:
                self.project_confirmed = True
            if p and p != self.project:
                with self.lock:
                    self.project = p
                    if m.get("write"):
                        self.known[p] = (0, 0)       # FL is writing it: watcher sees the save and pushes
                    else:
                        self.known.pop(p, None)
                self.log("Project: %s (%s)" % (p, "saved" if m.get("write") else "opened"))
                self.push_status()
        elif t == "evt":
            text = "%s  [%s]" % (m.get("hint", ""), m.get("win", ""))
            self.event(me, "action", text)
            self.net_send({"t": "evt", "hint": m.get("hint", ""), "win": m.get("win", ""), "from": me})
        elif t == "notes":
            n = len(m.get("n", []))
            self.event(me, "notes", "%s, pattern %s" % (m.get("name", m.get("c")), m.get("p")), value="%d notes" % n)
            m["from"] = me
            self.net_send(m)
        elif t == "needpush" and (self.role != "host" or time.time() < self.quiet_until):
            pass                             # only the host auto-pushes arrangement edits
        elif t == "needpush":
            if self.cfg.get("auto_sync_arrangement", True) and self._has_peers():
                self.arr_due = time.time() + 3.0
        elif t == "pull":
            if self.role == "host":
                # the host's project is the master: never ask a guest for theirs
                self.log("A guest's change couldn't be applied live here (%s) - it arrives when they save" % m.get("why", "?"))
            else:
                self.log("Out of sync (%s) - asking the host for the project" % m.get("why", "?"))
                self.event(me, "sync", "requested project: " + m.get("why", ""))
                self.net_send({"t": "pull", "why": m.get("why", "")})
        elif t == "selftest":
            keep = {k: v for k, v in m.items() if k != "t"}
            self.log("SELF-TEST " + json.dumps(keep))
            ok = m.get("ilmcp") and m.get("pr_sync")
            self.log("Self-test: live notes/channels/effects %s" % ("WORK" if ok else "NOT available - " + str(m.get("pr_error") or "ilmcp missing or async")))
        elif t == "loaded":
            self.fl_title = m.get("title", "")
            self._detect_project()
            with self.lock:
                src, self.dump_src = self.dump_src, None
            if src is not None and m.get("ok"):
                self.log("Project loaded - requesting live state")
                self.net_send({"t": "dump_req"}, dst=src)
        elif t == "take":
            if self.cfg.get("record_here", True) and self.cfg.get("push_takes", True):
                self.log("Take finished - saving so it gets pushed")
                self.save_and_push()
        elif t == "struct":
            if m.get("live"):
                return
            if self.cfg.get("auto_save_struct") and time.time() - self.last_struct_save > 5:
                self.last_struct_save = time.time()
                self.log("Structure changed (channel/plugin) - auto-saving to push")
                self.save_and_push()

    def _detect_project(self):
        p = mru_latest()
        if not p:
            return
        stem = os.path.splitext(os.path.basename(p))[0]
        hit = stem and re.search(r"(^|[\s\-\[(])" + re.escape(stem) + r"($|[\s\-\]).])", self.fl_title)
        if hit and p != self.project:
            with self.lock:
                self.project = p
            self.log("Project: " + p)
            self.push_status()

    # ---- network: host
    def _host_server(self):
        s = socket.socket()
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("0.0.0.0", int(self.cfg["port"])))
        except OSError as e:
            self.log("Can't listen on port %s: %s" % (self.cfg["port"], e))
            return
        s.listen(8)
        self.listener = s
        self.log("Hosting on port %s  (LAN IPs: %s)" % (self.cfg["port"], ", ".join(local_ips()) or "?"))
        if self.cfg.get("online") and self.running:
            self.tunnel = tunnel.HostTunnel(int(self.cfg["port"]), self.log, self._on_invite, self.cfg.get("invite_code"))
            self.tunnel.start()
        else:
            tunnel.stop_saved_tunnel()
        while self.running:
            try:
                sock, addr = s.accept()
            except OSError:
                break
            c = Conn(sock)
            c.addr = addr[0]
            threading.Thread(target=self._peer_reader, args=(c,), daemon=True).start()

    def _peer_reader(self, c):
        nonce = secrets.token_hex(16)
        c.send_json({"t": "challenge", "nonce": nonce, "proto": PROTO})
        c.sock.settimeout(15)
        try:
            kind, raw = c.read()
            m = json.loads(raw)
            want = hmac.new(self.cfg["password"].encode(), nonce.encode(), "sha256").hexdigest()
            if m.get("t") != "hello" or not hmac.compare_digest(str(m.get("auth", "")), want):
                c.send_json({"t": "denied", "why": "wrong password"})
                self.log("Rejected connection from %s (bad password)" % c.addr)
                c.close()
                return
            c.sock.settimeout(None)
            with self.lock:
                c.id = self.next_id
                self.next_id += 1
                c.name = str(m.get("name", "guest"))[:40]
                c.authed = True
                self.peers[c.id] = c
            c.send_json({"t": "welcome", "id": c.id, "host": self.cfg["name"]})
            self.log("%s joined from %s" % (c.name, c.addr))
            self._broadcast_peers()
            if self.project and os.path.isfile(self.project):
                threading.Thread(target=self.push_project, args=(c.id,), daemon=True).start()
            while self.running and c.alive:
                kind, raw = c.read()
                self._host_route(c, kind, raw)
        except (OSError, ConnectionError, ValueError) as e:
            if c.authed:
                self.log("%s left (%s)" % (c.name, e.__class__.__name__))
        c.close()
        with self.lock:
            self.peers.pop(c.id, None)
        self._broadcast_peers()

    def _broadcast_peers(self):
        with self.lock:
            names = [self.cfg["name"] + " (host)"] + [p.name for p in self.peers.values() if p.authed]
            peers = list(self.peers.values())
        for p in peers:
            p.send_json({"t": "peers", "list": names})
        self.push_status()

    def _host_route(self, c, kind, raw):
        if kind == B:
            fid = raw[:8]
            targets, local = self.routes.get(fid, ([], False))
            for p in targets:
                if p.alive:
                    p.send_bin(raw)
            if local:
                self._on_chunk(raw)
            return
        m = json.loads(raw)
        m["src"] = c.id
        dst = m.pop("dst", None)
        with self.lock:
            others = [p for p in self.peers.values() if p is not c and p.authed]
            target = self.peers.get(dst) if dst not in (None, 0) else None
        if m.get("t") == "file":
            fid = bytes.fromhex(m["fid"])
            if dst is None:
                self.routes[fid] = (others, True)
            elif dst == 0:
                self.routes[fid] = ([], True)
            else:
                self.routes[fid] = ([target] if target else [], False)
        data_targets = others if dst is None else ([target] if target else [])
        if data_targets:
            out = dict(m)
            for p in data_targets:
                p.send_json(out)
        if dst is None or dst == 0:
            self._on_net(m)

    # ---- network: join
    def _on_invite(self, url):
        code = self.cfg.get("invite_code")
        if url:
            self.log("Online (%s). Invite code for your friend: %s  (copied; it never changes)" % (url, code or url))
        self.ui_q.put(("invite", (code or url) if url else ""))

    def _join_loop(self):
        target = (self.cfg["host_ip"], int(self.cfg["port"]))
        if tunnel.is_invite(self.cfg["host_ip"]):
            self.gproxy = tunnel.GuestProxy(self.cfg["host_ip"], self.log)
            target = ("127.0.0.1", self.gproxy.port)
            self.log("Joining online via %s" % (self.gproxy.code or self.gproxy.host))
        while self.running:
            try:
                sock = socket.create_connection(target, timeout=10)
            except OSError as e:
                self.log("Connect to %s failed (%s) - retrying in 5s" % (self.cfg["host_ip"], e))
                for _ in range(50):
                    if not self.running:
                        return
                    time.sleep(0.1)
                continue
            sock.settimeout(None)
            c = Conn(sock)
            with self.lock:
                self.host = c
            try:
                while self.running and c.alive:
                    kind, raw = c.read()
                    if kind == B:
                        self._on_chunk(raw)
                        continue
                    m = json.loads(raw)
                    t = m.get("t")
                    if t == "challenge":
                        auth = hmac.new(self.cfg["password"].encode(), m["nonce"].encode(), "sha256").hexdigest()
                        c.send_json({"t": "hello", "name": self.cfg["name"], "auth": auth, "proto": PROTO})
                    elif t == "denied":
                        self.log("Host refused: " + m.get("why", ""))
                        self.running = False
                    elif t == "welcome":
                        c.authed = True
                        self.my_id = m["id"]
                        self.log("Connected to %s's session" % m.get("host", "host"))
                        self.push_status()
                    elif t == "peers":
                        self.peer_names = m.get("list", [])
                        self.push_status()
                    else:
                        self._on_net(m)
            except (OSError, ConnectionError, ValueError):
                pass
            c.close()
            with self.lock:
                self.host = None
            self.push_status()
            if self.running:
                self.log("Lost connection to host - reconnecting")
                time.sleep(2)

    # ---- routing (local origin)
    def net_send(self, obj, dst=None):
        if self.role == "host":
            obj["src"] = 0
            with self.lock:
                if dst is None:
                    targets = [p for p in self.peers.values() if p.authed]
                else:
                    t = self.peers.get(dst)
                    targets = [t] if t else []
            for p in targets:
                p.send_json(obj)
            return targets
        c = self.host
        if c and c.alive and c.authed:
            if dst is not None:
                obj["dst"] = dst
            c.send_json(obj)
            return [c]
        return []

    def _send_bin(self, targets, payload):
        for p in targets:
            if p.alive:
                p.send_bin(payload)

    # ---- incoming messages
    def _on_net(self, m):
        t = m.get("t")
        who = m.get("from", "?")
        if t in ("ops", "notes", "evt"):
            self.last_src = m.get("src")
        if t == "ops":
            ops = self._filter_in(m.get("ops", []))
            self.ops_in += len(ops)
            if m.get("dump"):
                self.log("Received live state from %s (%d values)" % (who, len(ops)))
                self.event(who, "sync", "live state", value="%d values" % len(ops))
            else:
                for k, v in ops:
                    label, val = describe_op(k, v)
                    self.event(who, "live", label, key=(who, k), value=val)
            self.script_send({"t": "ops", "ops": ops, "from": m.get("from", "")})
            self.push_status()
        elif t == "evt":
            self.event(who, "action", "%s  [%s]" % (m.get("hint", ""), m.get("win", "")))
        elif t == "notes":
            self.event(who, "notes", "%s, pattern %s" % (m.get("name", m.get("c")), m.get("p")),
                       value="%d notes" % len(m.get("n", [])))
            self.script_send({"t": "notes", "p": m.get("p"), "c": m.get("c"), "n": m.get("n", []),
                              "name": m.get("name", ""), "from": who})
        elif t == "pull":
            if self.role == "host":
                self.log("%s is out of sync (%s) - saving + pushing" % (who, m.get("why", "?")))
                self.save_and_push()
        elif t == "dump_req":
            if self.script:
                self.script_send({"t": "dump_req", "to": m.get("src")})
            else:
                self.log("Peer wants live state but FL Studio is not connected")
        elif t == "file":
            self._begin_file(m)
        elif t == "want":
            threading.Thread(target=self._send_samples, args=(m.get("hashes", []), m.get("src")), daemon=True).start()

    def save_and_push(self):
        if not self.project_confirmed:
            self.log("Can't sync yet - save the project once in FL (Ctrl+S) so FLLink knows which file it is")
            return
        if time.time() < self.quiet_until:
            self.arr_due = self.quiet_until + 1.0     # retry right after the quiet period
            return
        if not self.project or not os.path.isfile(self.project):
            self.log("Project was never saved - press Save As once so FLLink can sync it in the background")
            return
        if self.script:
            self.force_push = True
            self.script_send({"t": "save"})
        else:
            threading.Thread(target=self.push_project, daemon=True).start()

    def selftest(self):
        if not self.script:
            self.log("Self-test needs FL Studio connected")
            return
        self.log("Running self-test in FL (the piano roll may flash)...")
        self.script_send({"t": "selftest"})

    # ---- files: sending
    def collect_samples(self, data):
        out, seen = [], set()
        for text in flpfile.sample_paths(data):
            if text in seen:
                continue
            seen.add(text)
            path, factory = flpfile.resolve(text)
            if factory or not path:
                continue
            try:
                h = content_hash(path)
            except OSError:
                continue
            self.sample_src[h] = path
            out.append({"h": h, "p": text, "n": os.path.basename(path), "size": os.path.getsize(path)})
        return out

    def push_project(self, dst=None, manual=False):
        path = self.project
        if not path or not os.path.isfile(path):
            self.log("No project file to push - pick one or save in FL first")
            return
        if not self.project_confirmed and not manual:
            self.log("Not pushing %s yet - waiting for FL to confirm it's the open project (save once)" % os.path.basename(path))
            return
        try:
            data = open(path, "rb").read()
        except OSError as e:
            self.log("Can't read project: %s" % e)
            return
        samples = []
        if path.lower().endswith(".flp"):
            try:
                samples = self.collect_samples(data)
            except ValueError as e:
                self.log("Couldn't scan samples (%s) - sending project only" % e)
        st = os.stat(path)
        self.known[path] = (st.st_mtime_ns, st.st_size)
        meta = {"kind": "project", "name": safe_name(os.path.basename(path)),
                "samples": samples, "from": self.cfg["name"]}
        who = "everyone" if dst is None else "new peer"
        self.log("Pushing %s to %s (%d samples referenced)" % (meta["name"], who, len(samples)))
        self.event(self.cfg["name"], "project", "pushed " + meta["name"], value="%d samples" % len(samples))
        self._send_file_bytes(data, meta, dst)

    def _send_file_bytes(self, data, meta, dst):
        fid = secrets.token_bytes(8)
        hdr = dict(meta, t="file", fid=fid.hex(), size=len(data))
        targets = self.net_send(hdr, dst)
        for i in range(0, len(data), CHUNK):
            self._send_bin(targets, fid + data[i:i + CHUNK])

    def _send_samples(self, hashes, dst):
        for h in hashes:
            path = self.sample_src.get(h) or self.store.get(h)
            if not path or not os.path.isfile(path):
                self.log("Peer asked for unknown sample %s" % h[:8])
                continue
            size = os.path.getsize(path)
            if size > MAX_FILE:
                continue
            fid = secrets.token_bytes(8)
            hdr = {"t": "file", "kind": "sample", "h": h, "name": safe_name(os.path.basename(path)),
                   "fid": fid.hex(), "size": size}
            targets = self.net_send(hdr, dst)
            with open(path, "rb") as f:
                while True:
                    buf = f.read(CHUNK)
                    if not buf:
                        break
                    self._send_bin(targets, fid + buf)
        self.log("Sent %d samples" % len(hashes))

    # ---- files: receiving
    def _index_store(self):
        root = os.path.join(self.workdir, "_samples")
        for d in glob.glob(os.path.join(root, "*")):
            files = [f for f in glob.glob(os.path.join(d, "*")) if os.path.isfile(f)]
            if files:
                self.store[os.path.basename(d)] = files[0]

    def _begin_file(self, m):
        size = int(m.get("size", 0))
        if size < 0 or size > MAX_FILE:
            return
        tmpdir = os.path.join(self.workdir, "_incoming")
        os.makedirs(tmpdir, exist_ok=True)
        tmp = os.path.join(tmpdir, m["fid"] + ".part")
        fid = bytes.fromhex(m["fid"])
        info = {"meta": m, "tmp": tmp, "fh": open(tmp, "wb"), "left": size}
        with self.lock:
            self.incoming[fid] = info
        if m.get("kind") == "project":
            self.log("Receiving project %s from %s..." % (m.get("name"), m.get("from", "?")))
        if size == 0:
            self._finish_file(fid)

    def _on_chunk(self, raw):
        fid, data = raw[:8], raw[8:]
        with self.lock:
            info = self.incoming.get(fid)
        if not info:
            return
        info["fh"].write(data)
        info["left"] -= len(data)
        if info["left"] <= 0:
            self._finish_file(fid)

    def _finish_file(self, fid):
        with self.lock:
            info = self.incoming.pop(fid, None)
            self.routes.pop(fid, None)
        if not info:
            return
        info["fh"].close()
        m = info["meta"]
        if m.get("kind") == "sample":
            h = re.sub(r"[^0-9a-f]", "", str(m.get("h", "")))[:40]
            d = os.path.join(self.workdir, "_samples", h)
            os.makedirs(d, exist_ok=True)
            dest = os.path.join(d, safe_name(m.get("name")))
            os.replace(info["tmp"], dest)
            self.store[h] = dest
            with self.lock:
                pend = self.pending
                if pend:
                    pend["t"] = time.time()
                    pend["missing"].discard(h)
                    done = not pend["missing"]
                    if done:
                        self.pending = None
            if pend and done:
                self._finalize_project(pend["path"], pend["meta"])
        elif m.get("kind") == "project":
            name = safe_name(m.get("name", "project.flp"))
            stem = os.path.splitext(name)[0]
            d = os.path.join(self.workdir, "Projects", stem)
            os.makedirs(d, exist_ok=True)
            dest = os.path.join(d, name)
            if os.path.isfile(dest):
                hist = os.path.join(d, "_history")
                os.makedirs(hist, exist_ok=True)
                shutil.copy2(dest, os.path.join(hist, time.strftime("%Y%m%d-%H%M%S-") + name))
            os.replace(info["tmp"], dest)
            missing = {s["h"] for s in m.get("samples", [])
                       if s["h"] not in self.sample_src and s["h"] not in self.store}
            if missing:
                self.log("Fetching %d missing samples from %s" % (len(missing), m.get("from", "?")))
                with self.lock:
                    self.pending = {"path": dest, "meta": m, "missing": set(missing), "t": time.time()}
                self.net_send({"t": "want", "hashes": sorted(missing)}, dst=m.get("src"))
            else:
                self._finalize_project(dest, m)

    def _finalize_project(self, path, m):
        if path.lower().endswith(".flp") and m.get("samples"):
            mapping = {}
            for s in m["samples"]:
                local = self.sample_src.get(s["h"]) or self.store.get(s["h"])
                if local:
                    mapping[s["p"]] = local
            try:
                data = open(path, "rb").read()
                open(path, "wb").write(flpfile.rewrite_samples(data, mapping))
            except (OSError, ValueError) as e:
                self.log("Sample path rewrite failed: %s" % e)
        st = os.stat(path)
        self.known[path] = (st.st_mtime_ns, st.st_size)
        self.synced_hash[path] = file_hash(path)
        self.quiet_until = time.time() + 8.0
        self.event(m.get("from", "?"), "project", "new version " + os.path.basename(path))
        self.ui_q.put(("incoming", {"path": path, "from": m.get("from", "?"), "src": m.get("src")}))

    def open_project(self, path, src):
        exe = find_fl_exe()
        self.quiet_until = time.time() + 8.0
        with self.lock:
            self.project = path
            self.dump_src = src
        st = os.stat(path)
        self.known[path] = (st.st_mtime_ns, st.st_size)
        if self.script is not None and self.script.alive:
            # open inside the connected FL (with several FL copies, launching FL64 could pick the wrong one)
            self.log("Opening %s in FL Studio" % os.path.basename(path))
            try:
                import ctypes as _ct
                _ct.windll.user32.AllowSetForegroundWindow(-1)   # let FL come to the front to open it
            except Exception:
                pass
            self.script_send({"t": "open", "hex": path.encode("utf-16-le").hex()})
            return
        if fl_running():
            self.pending_open = path
            self.log("FL Studio isn't linked yet - %s opens as soon as it connects" % os.path.basename(path))
            return
        self.log("Opening %s in FL Studio" % os.path.basename(path))
        launcher = os.path.join(os.path.dirname(os.path.abspath(sys.argv[0])), "FLLink.exe")
        if os.path.isfile(launcher):
            exe = launcher
        try:
            if exe:
                subprocess.Popen([exe, path])
            else:
                os.startfile(path)
        except OSError as e:
            self.log("Couldn't open project: %s" % e)
        self.push_status()

    # ---- save watcher
    def _watcher(self):
        cand = None
        while self.running:
            time.sleep(1.0)
            with self.lock:
                pend = self.pending
                if pend and time.time() - pend["t"] > 90:
                    self.pending = None
                else:
                    pend = None
            if pend:
                self.log("%d samples never arrived - opening without them" % len(pend["missing"]))
                self._finalize_project(pend["path"], pend["meta"])
            if self.arr_due and time.time() >= self.arr_due:
                self.arr_due = 0.0
                self.log("Playlist/automation edits - syncing in the background")
                self.save_and_push()
            p = self.project
            if not p or not os.path.isfile(p):
                continue
            try:
                st = os.stat(p)
            except OSError:
                continue
            sig = (st.st_mtime_ns, st.st_size)
            if p not in self.known:
                self.known[p] = sig
                continue
            if sig == self.known[p]:
                cand = None
                continue
            if cand != (p, sig):
                cand = (p, sig)          # wait one more tick for the write to settle
                continue
            self.known[p] = sig
            cand = None
            forced, self.force_push = self.force_push, False
            if time.time() < self.quiet_until:
                continue                     # FL saving/loading what we just received
            h = file_hash(p)
            if h == self.synced_hash.get(p):
                continue                     # same content as last sync: nothing to push
            if (forced or self.cfg.get("auto_push", True)) and self._has_peers():
                self.log("Save detected")
                self.synced_hash[p] = h
                self.push_project()


# ------------------------------------------------------------------ UI

# ------------------------------------------------------------------ UI
C = dict(bg="#111317", card="#1a1d24", card2="#242833", line="#2e3340", fg="#e9ebf1",
         muted="#8a91a3", accent="#ff8a1e", accent_hi="#ffa54f", ok="#3fd07f", warn="#f2b33d",
         bad="#ef5a5a", remote="#74abff", sel="#323a4c")
FONT = ("Segoe UI", 10)
FONT_B = ("Segoe UI Semibold", 10)


def apply_theme(root):
    st = ttk.Style(root)
    st.theme_use("clam")
    root.configure(bg=C["bg"])
    st.configure(".", background=C["bg"], foreground=C["fg"], font=FONT, bordercolor=C["line"],
                 lightcolor=C["card2"], darkcolor=C["card2"], troughcolor=C["card"], focuscolor=C["card"],
                 fieldbackground=C["card2"], selectbackground=C["sel"], selectforeground=C["fg"],
                 insertcolor=C["fg"], arrowcolor=C["muted"])
    st.configure("Card.TFrame", background=C["card"])
    st.configure("Card.TLabel", background=C["card"])
    st.configure("Muted.TLabel", background=C["card"], foreground=C["muted"], font=("Segoe UI", 9))
    st.configure("Section.TLabel", background=C["card"], foreground=C["accent"], font=("Segoe UI Semibold", 9))
    st.configure("Title.TLabel", background=C["bg"], font=("Segoe UI Semibold", 16))
    st.configure("Sub.TLabel", background=C["bg"], foreground=C["muted"])
    st.configure("TEntry", fieldbackground=C["card2"], foreground=C["fg"], padding=(8, 5), borderwidth=1)
    st.map("TEntry", fieldbackground=[("disabled", C["card"])], foreground=[("disabled", C["muted"])],
           bordercolor=[("focus", C["accent"])], lightcolor=[("focus", C["accent"])], darkcolor=[("focus", C["accent"])])
    st.configure("TButton", background=C["card2"], foreground=C["fg"], padding=(14, 6), borderwidth=0, font=FONT)
    st.map("TButton", background=[("disabled", C["card"]), ("pressed", C["sel"]), ("active", C["line"])],
           foreground=[("disabled", C["muted"])])
    st.configure("Accent.TButton", background=C["accent"], foreground="#16120d", font=FONT_B)
    st.map("Accent.TButton", background=[("disabled", C["card2"]), ("pressed", C["accent"]), ("active", C["accent_hi"])],
           foreground=[("disabled", C["muted"])])
    st.configure("Danger.TButton", background="#3a2329", foreground="#ffb4b4", font=FONT_B)
    st.map("Danger.TButton", background=[("disabled", C["card"]), ("active", "#4c2a31")], foreground=[("disabled", C["muted"])])
    for s in ("TCheckbutton", "TRadiobutton"):
        st.configure(s, background=C["card"], foreground=C["fg"], indicatorbackground=C["card2"],
                     indicatorforeground="#16120d", indicatorrelief="flat", indicatormargin=(0, 0, 8, 0), padding=(2, 4))
        st.map(s, background=[("active", C["card"])], foreground=[("disabled", C["muted"])],
               indicatorbackground=[("selected", C["accent"]), ("active", C["line"])])
    st.configure("TNotebook", background=C["bg"], borderwidth=0, tabmargins=(0, 6, 0, 0),
                 bordercolor=C["card"], lightcolor=C["card"], darkcolor=C["card"])
    st.configure("TNotebook.Tab", background=C["bg"], foreground=C["muted"], padding=(16, 7), borderwidth=0, font=FONT_B)
    st.map("TNotebook.Tab", background=[("selected", C["card"]), ("active", C["card2"])],
           foreground=[("selected", C["fg"])], lightcolor=[("selected", C["card"])])
    st.configure("Treeview", background=C["card"], fieldbackground=C["card"], foreground=C["fg"], rowheight=24, borderwidth=0)
    st.map("Treeview", background=[("selected", C["sel"])])
    st.configure("Treeview.Heading", background=C["card2"], foreground=C["muted"], relief="flat", padding=(6, 5), font=FONT_B)
    st.map("Treeview.Heading", background=[("active", C["line"])])
    st.configure("Vertical.TScrollbar", background=C["card2"], troughcolor=C["card"], borderwidth=0, arrowsize=12)
    st.configure("TPanedwindow", background=C["line"])
    st.configure("Sash", sashthickness=4, gripcount=0)


def dark_titlebar(win):
    try:
        import ctypes as _ct
        win.update_idletasks()
        hwnd = _ct.windll.user32.GetParent(win.winfo_id())
        v = _ct.c_int(1)
        _ct.windll.dwmapi.DwmSetWindowAttribute(hwnd, 20, _ct.byref(v), 4)
    except Exception:
        pass


class Pill(tk.Label):
    """Status chip: coloured dot + text."""

    def __init__(self, master, text):
        super().__init__(master, bg=C["card2"], fg=C["muted"], font=("Segoe UI", 9), padx=10, pady=3)
        self.base = text
        self.set("off")

    def set(self, state, detail=""):
        col = {"ok": C["ok"], "wait": C["warn"], "off": C["muted"], "bad": C["bad"]}[state]
        self.configure(text="●  " + self.base + (": " + detail if detail else ""), fg=col)


def card(master, **kw):
    f = ttk.Frame(master, style="Card.TFrame", padding=kw.pop("padding", 14))
    return f


class EventViewer:
    """Live feed of everything happening in the session, local and remote."""

    COLS = ("time", "who", "kind", "what", "value")

    def __init__(self, parent, me):
        self.me = me
        self.win = card(parent, padding=(10, 8))
        bar = ttk.Frame(self.win, style="Card.TFrame")
        bar.pack(fill="x", pady=(0, 8))
        self.filt = tk.StringVar()
        self.filt.trace_add("write", lambda *a: self._refilter())
        e = ttk.Entry(bar, textvariable=self.filt, width=22)
        e.pack(side="left")
        self.kinds = {}
        for k in ("live", "action", "notes", "project", "sync"):
            v = tk.BooleanVar(value=True)
            self.kinds[k] = v
            ttk.Checkbutton(bar, text=k, variable=v, command=self._refilter).pack(side="left", padx=(10, 0))
        self.remote_only = tk.BooleanVar(value=False)
        self.paused = tk.BooleanVar(value=False)
        ttk.Button(bar, text="Clear", command=self._clear).pack(side="right")
        ttk.Checkbutton(bar, text="pause", variable=self.paused).pack(side="right", padx=8)
        ttk.Checkbutton(bar, text="others only", variable=self.remote_only, command=self._refilter).pack(side="right")
        frame = ttk.Frame(self.win, style="Card.TFrame")
        frame.pack(fill="both", expand=True)
        self.tree = ttk.Treeview(frame, columns=self.COLS, show="headings")
        for c, w in zip(self.COLS, (70, 100, 70, 360, 110)):
            self.tree.heading(c, text=c.upper() if c != "what" else "WHAT", anchor="w")
            self.tree.column(c, width=w, stretch=(c == "what"), anchor="w")
        sb = ttk.Scrollbar(frame, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.tree.tag_configure("remote", foreground=C["remote"])
        self.rows = []
        self.recent = {}

    def alive(self):
        return True

    def _match(self, e):
        _, who, kind, what, value, _ = e
        if kind in self.kinds and not self.kinds[kind].get():
            return False
        if self.remote_only.get() and who == self.me:
            return False
        f = self.filt.get().strip().lower()
        return not f or f in ("%s %s %s %s" % (who, kind, what, value)).lower()

    def add(self, e):
        self.rows.append(e)
        if len(self.rows) > 5000:
            del self.rows[:1000]
        if self.paused.get() or not self._match(e):
            return
        key = e[5]
        now = time.time()
        tag = () if e[1] == self.me else ("remote",)
        if key is not None and key in self.recent and now - self.recent[key][1] < 1.5 and self.tree.exists(self.recent[key][0]):
            iid = self.recent[key][0]
            self.tree.item(iid, values=e[:5], tags=tag)
        else:
            iid = self.tree.insert("", "end", values=e[:5], tags=tag)
            kids = self.tree.get_children()
            if len(kids) > 3000:
                self.tree.delete(*kids[:500])
        if key is not None:
            self.recent[key] = (iid, now)
        self.tree.see(iid)

    def _refilter(self):
        self.tree.delete(*self.tree.get_children())
        self.recent.clear()
        for e in self.rows[-3000:]:
            if self._match(e):
                tag = () if e[1] == self.me else ("remote",)
                self.tree.insert("", "end", values=e[:5], tags=tag)

    def _clear(self):
        self.rows.clear()
        self.recent.clear()
        self.tree.delete(*self.tree.get_children())


DEFAULTS = {
    "name": os.environ.get("USERNAME", "producer"),
    "role": "host",
    "host_ip": "",
    "port": DEFAULT_PORT,
    "password": "",
    "project": "",
    "sync_transport": True,
    "auto_push": True,
    "auto_open": True,
    "auto_save_struct": False,
    "record_here": True,
    "push_takes": True,
    "auto_sync_arrangement": True,
    "online": True,
    "script_port": SCRIPT_PORT + (int(PROFILE) - 1 if PROFILE.isdigit() else 0),
}


def profile_paths(profile):
    sfx = "" if profile == "1" else "-" + re.sub(r"[^\w]", "", profile)
    return os.path.join(APPDIR, "hub%s.json" % sfx), os.path.join(APPDIR, "hub%s.log" % sfx)


def load_cfg(path=None, profile=None):
    cfg = dict(DEFAULTS)
    if profile and profile.isdigit():
        cfg["script_port"] = SCRIPT_PORT + int(profile) - 1
    try:
        cfg.update(json.load(open(path or CFG_PATH, encoding="utf-8")))
    except (OSError, ValueError):
        pass
    return cfg


def save_cfg(cfg, path=None):
    os.makedirs(APPDIR, exist_ok=True)
    json.dump({k: v for k, v in cfg.items() if not k.startswith("_")},
              open(path or CFG_PATH, "w", encoding="utf-8"), indent=2)


OPTION_GROUPS = (
    ("LIVE", (("sync_transport", "Sync play / stop / record"),
              ("auto_sync_arrangement", "Sync playlist & automation edits in the background"))),
    ("PROJECT", (("auto_push", "Push project when I save (Ctrl+S)"),
                 ("auto_open", "Open incoming projects without asking"),
                 ("auto_save_struct", "Auto-save when channels / plugins change"))),
    ("ONLINE", (("online", "Host online: invite link works from anywhere (free, no time limit)"),)),
    ("RECORDING", (("record_here", "Record on this PC when anyone hits record (artist)"),
                   ("push_takes", "Auto-save + push after each take"))),
)


class HubPanel(ttk.Frame):
    """One complete hub (settings, status, events, log). The test window holds two."""

    def __init__(self, master, root, profile="1"):
        super().__init__(master, padding=(16, 14))
        self.root = root
        self.profile = profile
        self.cfg_path, self.log_path = profile_paths(profile)
        self.cfg = load_cfg(self.cfg_path, profile)
        self.q = queue.Queue()
        self.core = None
        self.v = {k: tk.StringVar(value=str(self.cfg[k])) for k in ("name", "host_ip", "port", "password")}
        self.role = tk.StringVar(value=self.cfg["role"])
        self.b = {k: tk.BooleanVar(value=self.cfg[k]) for grp in OPTION_GROUPS for k, _ in grp[1]}
        self.project = tk.StringVar(value=self.cfg.get("project") or "")

        # ---- header
        head = ttk.Frame(self)
        head.pack(fill="x")
        left = ttk.Frame(head)
        left.pack(side="left", fill="x", expand=True)
        ttk.Label(left, textvariable=self.v["name"], style="Title.TLabel").pack(anchor="w")
        self.sub = ttk.Label(left, style="Sub.TLabel")
        self.sub.pack(anchor="w")
        self.start_btn = ttk.Button(head, text="Start", style="Accent.TButton", command=self.start)
        self.start_btn.pack(side="right")
        self.stop_btn = ttk.Button(head, text="Stop", style="Danger.TButton", command=self.stop)
        pills = ttk.Frame(self)
        pills.pack(fill="x", pady=(10, 4))
        self.p_fl = Pill(pills, "FL Studio")
        self.p_fl.pack(side="left")
        self.p_net = Pill(pills, "Session")
        self.p_net.pack(side="left", padx=6)
        self.p_ops = Pill(pills, "Changes")
        self.p_ops.pack(side="left")
        self.p_proj = Pill(pills, "Project")
        self.p_proj.pack(side="left", padx=6)

        # ---- tabs
        nb = ttk.Notebook(self)
        nb.pack(fill="both", expand=True, pady=(6, 0))
        self.nb = nb
        nb.add(self._tab_session(nb), text="Session")
        nb.add(self._tab_options(nb), text="Options")
        self.viewer = EventViewer(nb, self.cfg.get("name", ""))
        nb.add(self.viewer.win, text="Events")
        nb.add(self._tab_log(nb), text="Log")
        for var in self.v.values():
            var.trace_add("write", lambda *a: self._header())
        self._mode()
        self.after(100, self._poll)

    # ---- tab builders
    def _field(self, f, r, label, widget, span=3):
        ttk.Label(f, text=label, style="Muted.TLabel").grid(row=r, column=0, sticky="w", pady=4, padx=(0, 12))
        widget.grid(row=r, column=1, columnspan=span, sticky="ew", pady=4)

    def _tab_session(self, nb):
        f = card(nb, padding=16)
        f.columnconfigure(1, weight=1)
        r = 0
        ttk.Label(f, text="CONNECTION", style="Section.TLabel").grid(row=r, column=0, columnspan=4, sticky="w", pady=(0, 6))
        r += 1
        self._field(f, r, "Your name", ttk.Entry(f, textvariable=self.v["name"]))
        r += 1
        mode = ttk.Frame(f, style="Card.TFrame")
        ttk.Radiobutton(mode, text="Host a session", value="host", variable=self.role, command=self._mode).pack(side="left")
        ttk.Radiobutton(mode, text="Join a session", value="join", variable=self.role, command=self._mode).pack(side="left", padx=16)
        self._field(f, r, "Mode", mode)
        r += 1
        self.ip_entry = ttk.Entry(f, textvariable=self.v["host_ip"])
        self.ip_entry.grid(row=r, column=1, sticky="ew", pady=4)
        ttk.Label(f, text="Host IP / invite", style="Muted.TLabel").grid(row=r, column=0, sticky="w", padx=(0, 12))
        ttk.Label(f, text="Port", style="Muted.TLabel").grid(row=r, column=2, sticky="e", padx=(12, 8))
        ttk.Entry(f, textvariable=self.v["port"], width=7).grid(row=r, column=3, sticky="w")
        r += 1
        self._field(f, r, "Password", ttk.Entry(f, textvariable=self.v["password"], show="•"))
        r += 1
        self.invite = tk.StringVar(value="")
        inv = ttk.Frame(f, style="Card.TFrame")
        inv.columnconfigure(0, weight=1)
        ttk.Entry(inv, textvariable=self.invite, state="readonly").grid(row=0, column=0, sticky="ew")
        ttk.Button(inv, text="Copy", command=self._copy_invite).grid(row=0, column=1, padx=(8, 0))
        self.inv_label = ttk.Label(f, text="Invite", style="Muted.TLabel")
        self.inv_label.grid(row=r, column=0, sticky="w", pady=4, padx=(0, 12))
        inv.grid(row=r, column=1, columnspan=3, sticky="ew", pady=4)
        self.inv_row = inv
        r += 1
        ttk.Label(f, text="PROJECT", style="Section.TLabel").grid(row=r, column=0, columnspan=4, sticky="w", pady=(16, 6))
        r += 1
        proj = ttk.Frame(f, style="Card.TFrame")
        proj.columnconfigure(0, weight=1)
        ttk.Entry(proj, textvariable=self.project).grid(row=0, column=0, sticky="ew")
        ttk.Button(proj, text="Browse", command=self._browse).grid(row=0, column=1, padx=(8, 0))
        ttk.Button(proj, text="Push now", command=self._push).grid(row=0, column=2, padx=(8, 0))
        self._field(f, r, "File", proj)
        r += 1
        ttk.Label(f, text="PEOPLE", style="Section.TLabel").grid(row=r, column=0, columnspan=4, sticky="w", pady=(16, 6))
        r += 1
        self.peers = tk.Listbox(f, height=4, bg=C["card2"], fg=C["fg"], bd=0, highlightthickness=0,
                                selectbackground=C["sel"], font=FONT, activestyle="none")
        self.peers.grid(row=r, column=0, columnspan=4, sticky="nsew")
        f.rowconfigure(r, weight=1)
        return f

    def _tab_options(self, nb):
        f = card(nb, padding=16)
        for title, items in OPTION_GROUPS:
            ttk.Label(f, text=title, style="Section.TLabel").pack(anchor="w", pady=(0 if title == "LIVE" else 14, 4))
            for k, text in items:
                ttk.Checkbutton(f, text=text, variable=self.b[k], command=self._opts).pack(anchor="w")
        ttk.Label(f, text="TOOLS", style="Section.TLabel").pack(anchor="w", pady=(14, 6))
        ttk.Button(f, text="Run FL self-test", command=lambda: self.core and self.core.selftest()).pack(anchor="w")
        return f

    def _tab_log(self, nb):
        f = card(nb, padding=(10, 8))
        self.logbox = tk.Text(f, state="disabled", wrap="word", bg=C["card"], fg=C["fg"], bd=0,
                              highlightthickness=0, font=("Cascadia Mono", 9), insertbackground=C["fg"])
        sb = ttk.Scrollbar(f, orient="vertical", command=self.logbox.yview)
        self.logbox.configure(yscrollcommand=sb.set)
        self.logbox.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        return f

    # ---- behaviour
    def _header(self):
        role = "Hosting" if self.role.get() == "host" else "Joining %s" % (self.v["host_ip"].get() or "...")
        self.sub.configure(text="%s  ·  port %s" % (role, self.v["port"].get()))
        self.viewer.me = self.v["name"].get()

    def _mode(self):
        self.ip_entry.configure(state="normal" if self.role.get() == "join" else "disabled")
        for w in (self.inv_label, self.inv_row):
            if self.role.get() == "host":
                w.grid()
            else:
                w.grid_remove()
        if not self.invite.get():
            self.invite.set((self.cfg.get("invite_code") or "press Start - your invite code appears here")
                            if self.b["online"].get()
                            else "turn on Options > Online to get an invite link")

    def _copy_invite(self):
        v = self.invite.get()
        if v.startswith("https://") or tunnel.is_code(v):
            self.root.clipboard_clear()
            self.root.clipboard_append(v)
        self._header()

    def _collect(self):
        for k, var in self.v.items():
            self.cfg[k] = var.get().strip() if k != "password" else var.get()
        self.cfg["role"] = self.role.get()
        for k, var in self.b.items():
            self.cfg[k] = var.get()
        self.cfg["project"] = self.project.get().strip()
        try:
            self.cfg["port"] = int(self.cfg["port"])
        except ValueError:
            self.cfg["port"] = DEFAULT_PORT
        save_cfg(self.cfg, self.cfg_path)

    def _opts(self):
        self._collect()
        if self.core:
            self.core.cfg.update(self.cfg)

    def _browse(self):
        p = filedialog.askopenfilename(parent=self.root, filetypes=[("FL Studio project", "*.flp *.zip"), ("All", "*.*")])
        if p:
            self.project.set(os.path.normpath(p))
            self._collect()
            if self.core:
                self.core.project = self.cfg["project"]
                self.core.known.pop(self.core.project, None)

    def _push(self):
        if not self.core:
            return
        self._collect()
        if self.cfg["project"]:
            self.core.project = self.cfg["project"]
        threading.Thread(target=self.core.push_project, kwargs={"manual": True}, daemon=True).start()

    def start(self):
        if self.core:
            return
        self._collect()
        if self.cfg["role"] == "join" and not self.cfg["host_ip"]:
            messagebox.showwarning("FLLink", "Paste the host's invite code (or IP address).", parent=self.root)
            return
        if self.cfg["role"] == "host" and not self.cfg.get("invite_code"):
            self.cfg["invite_code"] = tunnel.new_code()
            save_cfg(self.cfg, self.cfg_path)
        wd = WORKDIR if self.profile == "1" else os.path.join(WORKDIR, "profile-" + re.sub(r"[^\w]", "", self.profile))
        cfg = dict(self.cfg, _log_path=self.log_path, _workdir=wd)
        self.core = Core(cfg, self.q)
        self.core.start()
        self.start_btn.pack_forget()
        self.stop_btn.pack(side="right")
        self.p_fl.set("wait", "waiting")
        self.p_net.set("wait", "connecting")

    def stop(self):
        if self.core:
            self.core.stop()
            self.core = None
        self.stop_btn.pack_forget()
        self.start_btn.pack(side="right")
        for p in (self.p_fl, self.p_net, self.p_ops, self.p_proj):
            p.set("off")
        self.peers.delete(0, "end")

    def _log(self, text):
        self.logbox.configure(state="normal")
        self.logbox.insert("end", text + "\n")
        self.logbox.see("end")
        self.logbox.configure(state="disabled")

    def _incoming(self, data):
        """One prompt at a time; versions arriving while it's open replace the pending one."""
        self._log("New version from %s is ready to open" % data["from"])
        if self.cfg.get("auto_open"):
            self.core.open_project(data["path"], data["src"])
            return
        self._latest_in = data
        if getattr(self, "_asking", False):
            return
        self._asking = True
        try:
            try:
                self.root.deiconify()
                self.root.lift()
            except tk.TclError:
                pass
            ok = messagebox.askyesno(
                "FLLink - %s" % self.v["name"].get(),
                "[%s's FL Studio]\n\n%s pushed a new version of the project.\n\nOpen it now?\n"
                "(Your unsaved note/playlist edits that weren't pushed will be replaced.)" % (self.v["name"].get(), data["from"]),
                parent=self.root)
        finally:
            self._asking = False
        latest, self._latest_in = self._latest_in, None
        if not self.core or not latest:
            return
        if ok:
            self.core.open_project(latest["path"], latest["src"])
        else:
            self._log("Skipped incoming project (saved at %s)" % latest["path"])

    def _poll(self):
        try:
            while True:
                kind, data = self.q.get_nowait()
                if kind == "log":
                    self._log(data)
                elif kind == "evt":
                    self.viewer.add(data)
                elif kind == "status" and self.core:
                    self.p_fl.set("ok" if data["fl"] else "wait", "connected" if data["fl"] else "waiting")
                    self.p_net.set("ok" if data["net"] else "wait", "online" if data["net"] else "connecting")
                    if data.get("saved"):
                        self.p_proj.set("ok", os.path.basename(data["project"]))
                    elif self.cfg.get("role") == "join":
                        self.p_proj.set("off", "comes from host")
                    elif data["fl"]:
                        self.p_proj.set("bad", "save once (Ctrl+Shift+S)")
                    else:
                        self.p_proj.set("off")
                    sent, got = data["ops"]
                    self.p_ops.set("ok" if sent or got else "off", "%d sent · %d received" % (sent, got))
                    self.peers.delete(0, "end")
                    for n in data["peers"]:
                        self.peers.insert("end", "  " + n)
                    if data["project"] and data["project"] != self.project.get():
                        self.project.set(data["project"])
                        self.cfg["project"] = data["project"]
                elif kind == "invite":
                    self.invite.set(data or "reconnecting...")
                    if data:
                        self._copy_invite()
                elif kind == "incoming" and self.core:
                    self._incoming(data)
        except queue.Empty:
            pass
        self.after(100, self._poll)


def main():
    root = tk.Tk()
    apply_theme(root)
    if _arg("--test"):
        # one window, Artist (host) on the left, Engineer (joins 127.0.0.1) on the right
        root.title("FLLink Hub  —  test: Artist | Engineer")
        root.geometry("1400x840")
        root.minsize(1000, 600)
        pw = ttk.Panedwindow(root, orient="horizontal")
        pw.pack(fill="both", expand=True)
        panels = [HubPanel(pw, root, "1"), HubPanel(pw, root, "2")]
        for p in panels:
            pw.add(p, weight=1)
        root.after(300, panels[0].start)
        root.after(1300, panels[1].start)
    else:
        root.title("FLLink Hub" + ("" if PROFILE == "1" else " [%s]" % PROFILE))
        root.geometry("700x820")
        root.minsize(560, 600)
        p = HubPanel(root, root, PROFILE)
        p.pack(fill="both", expand=True)
        panels = [p]
        if _arg("--autostart"):
            root.after(300, p.start)

    def close():
        for p in panels:
            p.stop()
        root.destroy()
    root.protocol("WM_DELETE_WINDOW", close)
    dark_titlebar(root)
    root.mainloop()


if __name__ == "__main__":
    main()
