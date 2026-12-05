"""
FLLink online mode: host reachable from anywhere, free, no account, no time limit.

Host: a Cloudflare quick tunnel (cloudflared, downloaded once) exposes a local WebSocket
bridge as https://<words>.trycloudflare.com; the bridge pipes each WebSocket into the
Hub's normal TCP port. Guest: a local TCP proxy pipes the Hub's normal connection into
a WebSocket to that https address. Only the host needs cloudflared.
"""
import base64
import ctypes
import json
import hashlib
import os
import re
import secrets
import socket
import ssl
import struct
import subprocess
import threading
import time
import urllib.request

GUID = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
CF_URL = "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-windows-amd64.exe"
URL_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")
NO_WINDOW = 0x08000000


CODE_RE = re.compile(r"^fl-[a-z0-9]{10,}$")
NTFY = "https://ntfy.sh/fllink-"


def is_code(s):
    return bool(CODE_RE.match((s or "").strip().lower()))


def new_code():
    return "FL-" + "".join(secrets.choice("abcdefghjkmnpqrstuvwxyz23456789") for _ in range(12))


def is_invite(s):
    s = (s or "").strip().lower()
    return is_code(s) or "trycloudflare.com" in s or s.startswith("https://") or s.startswith("wss://")


def publish(code, url):
    """Point the permanent invite code at the current tunnel address (free, no account)."""
    req = urllib.request.Request(NTFY + code.lower(), data=url.encode(), method="POST",
                                 headers={"User-Agent": "FLLink", "Title": "FLLink host"})
    urllib.request.urlopen(req, timeout=15).read()


def resolve(code):
    """-> latest tunnel host for a code, or None."""
    req = urllib.request.Request(NTFY + code.lower() + "/json?poll=1&since=latest", headers={"User-Agent": "FLLink"})
    lines = urllib.request.urlopen(req, timeout=15).read().decode("utf-8", "replace").splitlines()
    msgs = [json.loads(l).get("message", "") for l in lines if l.strip()]
    msgs = [m for m in msgs if URL_RE.match(m)]
    return invite_host(msgs[-1]) if msgs else None


def invite_host(s):
    s = s.strip()
    s = re.sub(r"^(https?|wss?)://", "", s, flags=re.I)
    s = s.split("/")[0].split(":")[0]
    if "." not in s:                       # bare "words-words-words" code
        s += ".trycloudflare.com"
    return s


# ---------------------------------------------------------------- websocket framing
def ws_send(sock, payload, opcode=2, mask=False, lock=None):
    n = len(payload)
    hdr = bytearray([0x80 | opcode])
    mb = 0x80 if mask else 0
    if n < 126:
        hdr.append(mb | n)
    elif n < 65536:
        hdr.append(mb | 126)
        hdr += struct.pack(">H", n)
    else:
        hdr.append(mb | 127)
        hdr += struct.pack(">Q", n)
    if mask:
        key = secrets.token_bytes(4)
        hdr += key
        payload = _xor(payload, key)
    data = bytes(hdr) + payload
    if lock:
        with lock:
            sock.sendall(data)
    else:
        sock.sendall(data)


def _xor(data, key):
    if not data:
        return b""
    k = (key * (len(data) // 4 + 1))[:len(data)]
    return (int.from_bytes(data, "big") ^ int.from_bytes(k, "big")).to_bytes(len(data), "big")


def _recv_exact(sock, n):
    buf = bytearray()
    while len(buf) < n:
        c = sock.recv(min(n - len(buf), 1 << 20))
        if not c:
            raise ConnectionError("closed")
        buf += c
    return bytes(buf)


def ws_recv(sock):
    """-> (opcode, payload) of one frame."""
    b0, b1 = _recv_exact(sock, 2)
    n = b1 & 0x7F
    if n == 126:
        n = struct.unpack(">H", _recv_exact(sock, 2))[0]
    elif n == 127:
        n = struct.unpack(">Q", _recv_exact(sock, 8))[0]
    key = _recv_exact(sock, 4) if b1 & 0x80 else None
    data = _recv_exact(sock, n) if n else b""
    if key:
        data = _xor(data, key)
    return b0 & 0x0F, data


def _read_http_head(sock):
    buf = b""
    while b"\r\n\r\n" not in buf:
        c = sock.recv(4096)
        if not c:
            raise ConnectionError("closed during handshake")
        buf += c
        if len(buf) > 65536:
            raise ConnectionError("header too large")
    head, rest = buf.split(b"\r\n\r\n", 1)
    lines = head.decode("latin-1").split("\r\n")
    hdrs = {}
    for l in lines[1:]:
        if ":" in l:
            k, v = l.split(":", 1)
            hdrs[k.strip().lower()] = v.strip()
    return lines[0], hdrs, rest


class _Prefixed:
    """socket whose first recv() returns bytes already read past the HTTP head."""
    def __init__(self, sock, pre):
        self.s, self.pre = sock, pre

    def recv(self, n):
        if self.pre:
            d, self.pre = self.pre[:n], self.pre[n:]
            return d
        return self.s.recv(n)

    def sendall(self, d):
        return self.s.sendall(d)


def _close(*socks):
    for s in socks:
        try:
            s.shutdown(socket.SHUT_RDWR)
        except (OSError, AttributeError):
            pass
        try:
            s.close()
        except (OSError, AttributeError):
            pass


def _pipe_ws(ws, ws_raw, tcp, mask, alive):
    """Bidirectional: websocket <-> plain tcp. Returns when either side closes."""
    lock = threading.Lock()

    def tcp_to_ws():
        try:
            while True:
                d = tcp.recv(256 * 1024)
                if not d:
                    break
                ws_send(ws, d, 2, mask, lock)
        except OSError:
            pass
        _close(ws_raw, tcp)

    def pinger():                          # Cloudflare drops idle websockets after ~100 s
        while alive():
            time.sleep(20)
            try:
                ws_send(ws, b"", 9, mask, lock)
            except OSError:
                return

    threading.Thread(target=tcp_to_ws, daemon=True).start()
    threading.Thread(target=pinger, daemon=True).start()
    try:
        while True:
            op, d = ws_recv(ws)
            if op in (0, 1, 2):
                if d:
                    tcp.sendall(d)
            elif op == 8:
                break
            elif op == 9:
                ws_send(ws, d, 10, mask, lock)
    except (OSError, ConnectionError, ValueError):
        pass
    _close(ws_raw, tcp)


# ---------------------------------------------------------------- host side
def _cloudflared_path(log):
    here = os.path.dirname(os.path.abspath(__import__("sys").argv[0]))
    appdir = os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")), "FLLink")
    for p in (os.path.join(here, "cloudflared.exe"), os.path.join(here, "tools", "cloudflared.exe"),
              os.path.join(appdir, "cloudflared.exe")):
        if os.path.isfile(p) and os.path.getsize(p) > 1000000:
            return p
    dst = os.path.join(appdir, "cloudflared.exe")
    os.makedirs(appdir, exist_ok=True)
    log("Online: downloading Cloudflare tunnel (one time, ~60 MB)...")
    tmp = dst + ".part"
    with urllib.request.urlopen(CF_URL, timeout=60) as r, open(tmp, "wb") as f:
        while True:
            c = r.read(1 << 20)
            if not c:
                break
            f.write(c)
    os.replace(tmp, dst)
    log("Online: download done")
    return dst


class HostTunnel:
    """Keeps one cloudflared running across Hub restarts (same invite link until reboot).
    The WebSocket bridge listens on a fixed local port so a surviving tunnel finds the new Hub."""

    def __init__(self, tcp_port, log, on_url, code=None):
        self.tcp_port, self.log, self.on_url, self.code = tcp_port, log, on_url, code
        self.bridge_port = tcp_port - 10
        self.running = False
        self.srv = None
        self.url = None

    def start(self):
        self.running = True
        threading.Thread(target=self._run, daemon=True).start()

    def stop(self):
        """Hub stopped: close the bridge; the tunnel stays up so the link survives a restart."""
        self.running = False
        _close(self.srv)

    def _bridge_server(self):
        s = socket.socket()
        for _ in range(20):
            try:
                s.bind(("127.0.0.1", self.bridge_port))
                break
            except OSError:
                time.sleep(0.5)
        else:
            raise OSError("local port %d busy" % self.bridge_port)
        s.listen(16)
        self.srv = s
        threading.Thread(target=self._accept, args=(s,), daemon=True).start()

    def _accept(self, s):
        while self.running:
            try:
                c, _ = s.accept()
            except OSError:
                return
            threading.Thread(target=self._handle, args=(c,), daemon=True).start()

    def _handle(self, c):
        try:
            line, hdrs, rest = _read_http_head(c)
            key = hdrs.get("sec-websocket-key")
            if not key or "websocket" not in hdrs.get("upgrade", "").lower():
                body = b"FLLink host is online. Paste this address into FLLink Hub > Join."
                c.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: %d\r\n"
                          b"Connection: close\r\n\r\n" % len(body) + body)
                _close(c)
                return
            acc = base64.b64encode(hashlib.sha1(key.encode() + GUID).digest())
            c.sendall(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                      b"Sec-WebSocket-Accept: " + acc + b"\r\n\r\n")
            tcp = socket.create_connection(("127.0.0.1", self.tcp_port), timeout=10)
            tcp.settimeout(None)
            tcp.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except (OSError, ConnectionError):
            _close(c)
            return
        _pipe_ws(_Prefixed(c, rest), c, tcp, False, lambda: self.running)

    def _spawn(self, exe):
        logf = os.path.join(APPDIR, "cloudflared.log")
        out = open(logf, "wb")
        p = subprocess.Popen([exe, "tunnel", "--no-autoupdate", "--url", "http://127.0.0.1:%d" % self.bridge_port],
                             stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                             creationflags=NO_WINDOW | 0x00000200)      # + CREATE_NEW_PROCESS_GROUP
        out.close()
        url, t0 = None, time.time()
        while self.running and time.time() - t0 < 60 and _alive(p.pid):
            try:
                m = [u for u in URL_RE.findall(open(logf, encoding="utf-8", errors="replace").read())
                     if "api.trycloudflare.com" not in u]
            except OSError:
                m = []
            if m:
                url = m[0]
                break
            time.sleep(0.5)
        if not url:
            _kill(p.pid)
            return None, None
        _save_state({"pid": p.pid, "url": url, "bridge": self.bridge_port})
        return p.pid, url

    def _publish(self, url):
        if not self.code:
            return
        for i in range(5):
            try:
                publish(self.code, url)
                return
            except Exception as e:
                if i == 4:
                    self.log("Online: couldn't publish invite code (%s) - share the link instead: %s" % (e, url))
                time.sleep(3)

    def _wait_dns(self, url):
        """A brand-new tunnel name takes a few seconds to exist; announce it once it does."""
        host = invite_host(url)
        for _ in range(30):
            if not self.running:
                return
            try:
                socket.getaddrinfo(host, 443)
                return
            except OSError:
                time.sleep(2)

    def _run(self):
        try:
            self._bridge_server()
        except OSError as e:
            self.log("Online: %s" % e)
            return
        st = _load_state()
        pid, url = st.get("pid"), st.get("url")
        exe = None
        if pid and url and st.get("bridge") == self.bridge_port and _alive(pid, "cloudflared"):
            self.log("Online: tunnel still up from last time - same invite link")
        else:
            if pid and _alive(pid, "cloudflared"):
                _kill(pid)
            pid = url = None
        delay = 3
        while self.running:
            if not url:
                if not exe:
                    try:
                        exe = _cloudflared_path(self.log)
                    except Exception as e:
                        self.log("Online: couldn't get the Cloudflare tunnel (%s). LAN / IP still works." % e)
                        return
                self.log("Online: opening tunnel...")
                pid, url = self._spawn(exe)
                if not url:
                    if not self.running:
                        return
                    self.log("Online: tunnel didn't open - retrying in %d s" % delay)
                    time.sleep(delay)
                    delay = min(delay * 2, 60)
                    continue
                delay = 3
            self.url = url
            self._wait_dns(url)
            self._publish(url)
            self.on_url(url)
            last = time.time()
            while self.running and _alive(pid):
                time.sleep(2)
                if time.time() - last > 4 * 3600:     # ntfy keeps messages ~12 h; refresh
                    self._publish(url)
                    last = time.time()
            if not self.running:
                return
            self.log("Online: tunnel closed - reopening (invite code stays the same)")
            self.on_url(None)
            url = None


APPDIR = os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")), "FLLink")
STATE = os.path.join(APPDIR, "tunnel.json")


def _load_state():
    try:
        return json.load(open(STATE, encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save_state(d):
    os.makedirs(APPDIR, exist_ok=True)
    json.dump(d, open(STATE, "w", encoding="utf-8"))


def _alive(pid, name=None):
    k = ctypes.windll.kernel32
    h = k.OpenProcess(0x1000, False, int(pid))          # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return False
    try:
        code = ctypes.c_ulong()
        if not k.GetExitCodeProcess(h, ctypes.byref(code)) or code.value != 259:   # STILL_ACTIVE
            return False
        if name:
            buf = ctypes.create_unicode_buffer(1024)
            n = ctypes.c_ulong(1024)
            if not k.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(n)):
                return False
            return name.lower() in os.path.basename(buf.value).lower()
        return True
    finally:
        k.CloseHandle(h)


def _kill(pid):
    k = ctypes.windll.kernel32
    h = k.OpenProcess(0x0001, False, int(pid))          # PROCESS_TERMINATE
    if h:
        k.TerminateProcess(h, 0)
        k.CloseHandle(h)


def stop_saved_tunnel():
    """Online turned off: close a tunnel left running by an earlier Hub."""
    st = _load_state()
    if st.get("pid") and _alive(st["pid"], "cloudflared"):
        _kill(st["pid"])
    try:
        os.remove(STATE)
    except OSError:
        pass


# ---------------------------------------------------------------- guest side
def ws_connect(host, timeout=15):
    raw = socket.create_connection((host, 443), timeout=timeout)
    ctx = ssl.create_default_context()
    s = ctx.wrap_socket(raw, server_hostname=host)
    key = base64.b64encode(secrets.token_bytes(16)).decode()
    s.sendall(("GET /fllink HTTP/1.1\r\nHost: %s\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
               "Sec-WebSocket-Key: %s\r\nSec-WebSocket-Version: 13\r\nUser-Agent: FLLink\r\n\r\n"
               % (host, key)).encode())
    line, hdrs, rest = _read_http_head(s)
    if " 101 " not in line + " ":
        _close(s)
        code = line.split(" ")[1] if " " in line else line
        raise ConnectionError("host not online at this invite (HTTP %s)" % code)
    want = base64.b64encode(hashlib.sha1(key.encode() + GUID).digest()).decode()
    if hdrs.get("sec-websocket-accept") != want:
        _close(s)
        raise ConnectionError("bad websocket handshake")
    s.settimeout(None)
    return s, rest


class GuestProxy:
    """Local 127.0.0.1:<port> that tunnels each connection to the host's invite."""
    def __init__(self, invite, log):
        self.code = invite.strip() if is_code(invite) else None
        self.host = None if self.code else invite_host(invite)
        self.log = log
        self.running = True
        self.srv = socket.socket()
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen(4)
        self.port = self.srv.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def stop(self):
        self.running = False
        _close(self.srv)

    def _accept(self):
        while self.running:
            try:
                c, _ = self.srv.accept()
            except OSError:
                return
            threading.Thread(target=self._handle, args=(c,), daemon=True).start()

    def _handle(self, c):
        host = self.host
        try:
            if self.code:                      # follow the host's current tunnel
                try:
                    host = resolve(self.code)
                except Exception as e:         # lookup service down: reuse the last address
                    host = getattr(self, "_last", None)
                    if not host:
                        raise ConnectionError("invite lookup failed (%s)" % e)
                if not host:
                    raise ConnectionError("host isn't online yet (code %s)" % self.code)
                if host != getattr(self, "_last", None):
                    self.log("Online: %s -> %s" % (self.code, host))
                    self._last = host
            ws, rest = ws_connect(host)
        except Exception as e:
            self.log("Online: can't reach host (%s)" % e)
            _close(c)
            return
        c.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        _pipe_ws(_Prefixed(ws, rest), ws, c, True, lambda: self.running)
