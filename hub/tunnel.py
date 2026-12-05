"""
FLLink online mode: host reachable from anywhere, free, no account, no time limit.

Host: a Cloudflare quick tunnel (cloudflared, downloaded once) exposes a local WebSocket
bridge as https://<words>.trycloudflare.com; the bridge pipes each WebSocket into the
Hub's normal TCP port. Guest: a local TCP proxy pipes the Hub's normal connection into
a WebSocket to that https address. Only the host needs cloudflared.
"""
import base64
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


def is_invite(s):
    s = (s or "").strip().lower()
    return "trycloudflare.com" in s or s.startswith("https://") or s.startswith("wss://")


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
    def __init__(self, tcp_port, log, on_url):
        self.tcp_port, self.log, self.on_url = tcp_port, log, on_url
        self.running = False
        self.proc = None
        self.srv = None
        self.url = None

    def start(self):
        self.running = True
        threading.Thread(target=self._run, daemon=True).start()

    def stop(self):
        self.running = False
        _close(self.srv)
        if self.proc:
            try:
                self.proc.kill()
            except OSError:
                pass

    def _bridge_server(self):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        s.listen(16)
        self.srv = s
        threading.Thread(target=self._accept, args=(s,), daemon=True).start()
        return s.getsockname()[1]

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

    def _run(self):
        try:
            exe = _cloudflared_path(self.log)
        except Exception as e:
            self.log("Online: couldn't get the Cloudflare tunnel (%s). LAN / IP still works." % e)
            return
        port = self._bridge_server()
        delay = 3
        while self.running:
            self.url = None
            try:
                self.proc = subprocess.Popen(
                    [exe, "tunnel", "--no-autoupdate", "--url", "http://127.0.0.1:%d" % port],
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                    creationflags=NO_WINDOW)
            except OSError as e:
                self.log("Online: tunnel failed to start (%s)" % e)
                return
            self.log("Online: opening tunnel...")
            started = time.time()
            for raw in self.proc.stdout:
                line = raw.decode("utf-8", "replace")
                m = URL_RE.search(line)
                if m and not self.url and "api.trycloudflare.com" not in m.group(0):
                    self.url = m.group(0)
                    self.on_url(self.url)
                    delay = 3
            self.proc.wait()
            if not self.running:
                break
            if time.time() - started > 60:
                delay = 3
            self.log("Online: tunnel closed - reopening in %d s (invite will change)" % delay)
            self.on_url(None)
            time.sleep(delay)
            delay = min(delay * 2, 60)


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
        self.host = invite_host(invite)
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
        try:
            ws, rest = ws_connect(self.host)
        except (OSError, ConnectionError, ssl.SSLError) as e:
            self.log("Online: can't reach %s (%s)" % (self.host, e))
            _close(c)
            return
        c.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        _pipe_ws(_Prefixed(ws, rest), ws, c, True, lambda: self.running)
