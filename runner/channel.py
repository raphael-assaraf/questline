"""Byte-relay channel: the container reaches a port on the user's machine.

WHY A BYTE RELAY, NOT AN HTTP PROXY. The fleet films a page from a Modal
container. When the page lives on the developer's own machine
(localhost:3000) the container needs a way in, and the user's machine must
not open an inbound port. So the container runs the server and the CLI
dials OUT to it (the BrowserStack Local / `stripe listen` shape, see
docs/specs/TUNNEL.md). What travels over that socket is RAW BYTES, in
order, per connection. Nothing here parses HTTP. That is the whole point:
keep-alive, chunked bodies, SSE, 304s, redirects, and a websocket the app
itself opens all work unchanged, because the relay never has an opinion
about them. An HTTP proxy would have to be correct about every one of
those; a pipe only has to be correct about bytes.

THE SAME-PORT-NUMBER TRICK. Inside the container the listener binds
127.0.0.1:<the user's own port number> — 3000 if the dev server is on
3000. Chrome then browses http://127.0.0.1:3000 and sends `Host:
127.0.0.1:3000`, which is what the dev server already expects, so
absolute redirects, cookie hosts, CORS origins, and framework host checks
all line up without rewriting a single header. That is only possible
because we relay bytes: an HTTP proxy would be tempted to rewrite, and
every rewrite is a new way to be wrong.

STDLIB ONLY. questline's base install has zero dependencies and installs
in 0.3s; that is a feature we do not spend. So RFC 6455 is implemented
here in about two hundred lines: the two handshakes, masked client frames,
fragmentation, ping/pong and close. socket, ssl, base64, hashlib, struct,
os, threading, selectors, urllib.parse, time, errno — nothing else.

FRAMING. One websocket carries many connections, because one page load
opens several at once. Each websocket BINARY message is exactly one
channel message:

    [1 byte type][4 byte stream id][4 byte length][payload]
     big-endian, so 9 bytes of header, length == len(payload)

    type 1 OPEN   a new connection arrived; payload empty
    type 2 DATA   payload is raw bytes for that stream, in order
    type 3 CLOSE  that connection ended; payload empty

Stream ids are allocated by the container side only (it is the end that
accepts connections), so the two ends can never collide. Bounds: payload
<= 1 MiB, streams <= 64, and the channel closes itself after
`idle_timeout_s` with no traffic.

Both public calls return immediately and work on daemon threads:

    serve_channel(port, key, local_port)   -> ChannelServer   (container)
    connect_channel(url, key, local_port)  -> ChannelClient   (CLI)

Run this file directly for the self-test.
"""

from __future__ import annotations

import base64
import errno
import hashlib
import os
import selectors
import socket
import ssl
import struct
import threading
import time
import urllib.parse

# ── protocol constants ─────────────────────────────────────────────────────

_GUID = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"  # RFC 6455 handshake salt
AUTH_HEADER = "X-Questline-Channel-Key"

OPEN, DATA, CLOSE = 1, 2, 3
_HDR = struct.Struct("!BII")  # type, stream id, payload length

MAX_PAYLOAD = 1 << 20  # 1 MiB, refused above this
MAX_STREAMS = 64
_MAX_MESSAGE = MAX_PAYLOAD + _HDR.size
_MAX_PENDING = 4 << 20  # bytes buffered for a stream that is still connecting
_READ_CHUNK = 1 << 16  # 64 KiB: the largest DATA payload we ever produce
_FRAGMENT = 1 << 15  # outgoing messages larger than this are fragmented
_POLL_S = 0.5  # how often a blocked reader re-checks the stop flag
_HANDSHAKE_MAX = 16 << 10
_CONNECT_TIMEOUT_S = 10.0

_CONT, _TEXT, _BIN, _CLOSE_OP, _PING, _PONG = 0x0, 0x1, 0x2, 0x8, 0x9, 0xA

_REASONS = {
    400: "Bad Request",
    401: "Unauthorized",
    409: "Conflict",
    426: "Upgrade Required",
    431: "Request Header Fields Too Large",
}


class ChannelError(Exception):
    """The channel could not be established."""


class _Gone(Exception):
    """The websocket ended: peer close, socket error, or our own stop."""


# ── small helpers ──────────────────────────────────────────────────────────


def _accept_token(key: str) -> str:
    return base64.b64encode(hashlib.sha1(key.encode("latin-1") + _GUID).digest()).decode()


def _same_secret(a: str, b: str) -> bool:
    """Compare two keys through their digests, so the comparison time says
    nothing about how many leading characters matched."""
    return hashlib.sha256(a.encode()).digest() == hashlib.sha256(b.encode()).digest()


def _mask(data: bytes, key: bytes) -> bytes:
    """RFC 6455 masking. One big-integer XOR instead of a per-byte loop:
    the per-byte version costs ~10 ms on a 64 KiB frame, which is a real
    tax on every chunk of every response."""
    if not data:
        return data
    pad = -len(data) % 4
    wide = key * ((len(data) + pad) // 4)
    out = int.from_bytes(data + b"\x00" * pad, "big") ^ int.from_bytes(wide, "big")
    return out.to_bytes(len(data) + pad, "big")[: len(data)]


def _frame(op: int, payload: bytes, fin: bool, mask_out: bool) -> bytes:
    b0 = (0x80 if fin else 0x00) | op
    flag = 0x80 if mask_out else 0x00
    n = len(payload)
    if n < 126:
        head = struct.pack("!BB", b0, flag | n)
    elif n < 1 << 16:
        head = struct.pack("!BBH", b0, flag | 126, n)
    else:
        head = struct.pack("!BBQ", b0, flag | 127, n)
    if not mask_out:
        return head + payload
    key = os.urandom(4)
    return head + key + _mask(payload, key)


def _encode(op: int, payload: bytes, mask_out: bool) -> bytes:
    if len(payload) <= _FRAGMENT or op >= 0x8:  # control frames never fragment
        return _frame(op, payload, True, mask_out)
    parts, off = [], 0
    while off < len(payload):
        chunk = payload[off : off + _FRAGMENT]
        off += len(chunk)
        parts.append(_frame(op if not parts else _CONT, chunk, off >= len(payload), mask_out))
    return b"".join(parts)


def _poll(sel: selectors.BaseSelector, timeout: float) -> bool:
    """True when the socket may be readable. A closed or unregistered fd
    answers True on purpose: the following recv reports the real error."""
    try:
        return bool(sel.select(timeout))
    except (OSError, ValueError):
        return True


def _http_reply(sock: socket.socket, status: int, text: str) -> None:
    body = (text + "\n").encode()
    head = (
        f"HTTP/1.1 {status} {_REASONS.get(status, 'Error')}\r\n"
        f"Content-Type: text/plain; charset=utf-8\r\n"
        f"Content-Length: {len(body)}\r\n"
        f"Connection: close\r\n\r\n"
    ).encode()
    try:
        sock.sendall(head + body)
    except OSError:
        pass


def _read_head(sock: socket.socket) -> tuple[bytes, bytes]:
    """Read up to the end of an HTTP header block. Returns (head, leftover);
    the leftover matters because the peer may pipeline a frame behind it."""
    raw = b""
    while b"\r\n\r\n" not in raw:
        chunk = sock.recv(4096)
        if not chunk:
            raise ChannelError("the peer closed during the handshake")
        raw += chunk
        if len(raw) > _HANDSHAKE_MAX:
            raise ChannelError("handshake headers are too large")
    head, rest = raw.split(b"\r\n\r\n", 1)
    return head, rest


def _headers(head: bytes) -> tuple[str, dict[str, str]]:
    lines = head.decode("latin-1").split("\r\n")
    out: dict[str, str] = {}
    for line in lines[1:]:
        if ":" in line:
            name, _, value = line.partition(":")
            out[name.strip().lower()] = value.strip()
    return lines[0] if lines else "", out


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


# ── sockets ────────────────────────────────────────────────────────────────


class _Wire:
    """A blocking socket plus a selector.

    The socket itself never gets a timeout: `sendall` cannot report how much
    it wrote when it times out, so a timeout there corrupts the byte stream
    it is our whole job to keep intact. Readers poll the selector instead.
    """

    def __init__(self, sock: socket.socket) -> None:
        self.sock = sock
        self.sel = selectors.DefaultSelector()
        self.sel.register(sock, selectors.EVENT_READ)
        self._send_lock = threading.Lock()
        self._shut = False

    def recv(self, stop: threading.Event) -> bytes:
        while True:
            if stop.is_set() or self._shut:
                raise _Gone("stopped")
            # TLS can hold decrypted bytes the kernel poll cannot see.
            if not (isinstance(self.sock, ssl.SSLSocket) and self.sock.pending()):
                if not _poll(self.sel, _POLL_S):
                    continue
            try:
                return self.sock.recv(_READ_CHUNK)  # b"" means the peer closed
            except OSError as exc:
                if exc.errno == errno.EINTR:
                    continue
                raise _Gone(f"recv: {exc}") from exc

    def sendall(self, data: bytes) -> None:
        with self._send_lock:
            if self._shut:
                raise _Gone("send on a closed socket")
            try:
                self.sock.sendall(data)
            except OSError as exc:
                raise _Gone(f"send: {exc}") from exc

    def close(self) -> None:
        self._shut = True
        try:
            self.sock.shutdown(socket.SHUT_RDWR)  # wakes a blocked reader
        except OSError:
            pass
        try:
            self.sock.close()
        finally:
            try:
                self.sel.close()
            except (OSError, ValueError):
                pass


class _WebSocket(_Wire):
    """RFC 6455 over a _Wire. `mask_out` is True on the CLI side: a client
    masks what it sends and must receive unmasked, a server the reverse."""

    def __init__(self, sock: socket.socket, mask_out: bool, prefix: bytes = b"") -> None:
        super().__init__(sock)
        self.mask_out = mask_out
        self._buf = bytearray(prefix)
        self.last_io = time.time()

    def _exact(self, n: int, stop: threading.Event) -> bytes:
        while len(self._buf) < n:
            chunk = self.recv(stop)
            if not chunk:
                raise _Gone("the peer closed the socket")
            self._buf.extend(chunk)
            self.last_io = time.time()
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def read_message(self, stop: threading.Event) -> bytes:
        """One complete binary message, reassembled across continuation
        frames. Control frames are answered here and never returned."""
        parts: list[bytes] = []
        started = False
        total = 0
        while True:
            b0, b1 = self._exact(2, stop)
            fin, op = b0 & 0x80, b0 & 0x0F
            masked, n = bool(b1 & 0x80), b1 & 0x7F
            if masked != (not self.mask_out):
                raise _Gone("frame masked in the wrong direction")
            if n == 126:
                n = struct.unpack("!H", self._exact(2, stop))[0]
            elif n == 127:
                n = struct.unpack("!Q", self._exact(8, stop))[0]
            if n > _MAX_MESSAGE:
                raise _Gone(f"frame of {n} bytes is over the limit")
            key = self._exact(4, stop) if masked else b""
            body = self._exact(n, stop) if n else b""
            if masked:
                body = _mask(body, key)
            if op >= 0x8:
                if not fin:
                    raise _Gone("control frames cannot be fragmented")
                if op == _PING:
                    self.send(_PONG, body)
                elif op == _CLOSE_OP:
                    raise _Gone("the peer sent close")
                continue
            if op == _CONT:
                if not started:
                    raise _Gone("continuation frame with no start")
            elif op == _BIN:
                if started:
                    raise _Gone("a second message started mid-message")
                started = True
            else:
                raise _Gone("this protocol carries binary frames only")
            total += len(body)
            if total > _MAX_MESSAGE:
                raise _Gone("message is over the limit")
            parts.append(body)
            if fin:
                return b"".join(parts)

    def send(self, op: int, payload: bytes = b"") -> None:
        # One sendall for the whole message: fragments of one message must
        # not interleave with another thread's frames.
        self.sendall(_encode(op, payload, self.mask_out))
        self.last_io = time.time()

    def bye(self) -> None:
        try:
            self.send(_CLOSE_OP, struct.pack("!H", 1000))
        except (_Gone, OSError):
            pass


# ── streams ────────────────────────────────────────────────────────────────


class _Stream:
    """One relayed TCP connection. The CLI side buffers what arrives before
    its socket to the dev server is up, so an OPEN followed immediately by
    the request bytes cannot lose them."""

    def __init__(self, sid: int) -> None:
        self.sid = sid
        self.wire: _Wire | None = None
        self.pending = bytearray()
        self.lock = threading.Lock()
        self.closed = False

    def attach(self, wire: _Wire) -> None:
        with self.lock:
            if self.closed:
                raise _Gone("the stream closed while it was connecting")
            self.wire = wire
            queued = bytes(self.pending)
            self.pending.clear()
        if queued:
            wire.sendall(queued)

    def write(self, data: bytes) -> None:
        with self.lock:
            if self.closed:
                return
            if self.wire is None:
                if len(self.pending) + len(data) > _MAX_PENDING:
                    raise _Gone("too much buffered before the stream connected")
                self.pending.extend(data)
                return
            wire = self.wire
        # Outside the lock: a slow reader on the far end must not be able to
        # block close(). Only the pump thread writes to a given stream, so
        # byte order is still guaranteed.
        wire.sendall(data)

    def close(self) -> None:
        with self.lock:
            if self.closed:
                return
            self.closed = True
            wire, self.wire = self.wire, None
            self.pending.clear()
        if wire is not None:
            wire.close()


# ── the relay both ends share ──────────────────────────────────────────────


class _Relay:
    """Pumps channel messages over one websocket and keeps the stream table.

    The container side also owns a TCP listener (see `serve_listener`) and is
    the only end that allocates stream ids.
    """

    def __init__(self, ws: _WebSocket, idle_timeout_s: float, local_port: int = 0) -> None:
        self.ws = ws
        self.idle_timeout_s = idle_timeout_s
        self.local_port = local_port
        self.stop = threading.Event()
        self.streams: dict[int, _Stream] = {}
        self.slock = threading.Lock()
        self.threads: list[threading.Thread] = []
        self.listener: socket.socket | None = None
        self.lsel: selectors.BaseSelector | None = None
        self.reason = ""
        self._next_sid = 0
        self._down = threading.Lock()

    # -- plumbing --

    def _spawn(self, name: str, fn) -> None:
        self.threads = [t for t in self.threads if t.is_alive()]
        t = threading.Thread(target=fn, name=name, daemon=True)
        self.threads.append(t)
        t.start()

    def start(self) -> None:
        self._spawn("qa-channel-pump", self._pump)
        self._spawn("qa-channel-idle", self._watchdog)

    def send(self, kind: int, sid: int, payload: bytes = b"") -> None:
        self.ws.send(_BIN, _HDR.pack(kind, sid, len(payload)) + payload)

    def _new_sid(self) -> int:
        self._next_sid = (self._next_sid + 1) & 0xFFFFFFFF or 1
        return self._next_sid

    # -- message pump --

    def _pump(self) -> None:
        try:
            while not self.stop.is_set():
                msg = self.ws.read_message(self.stop)
                if len(msg) < _HDR.size:
                    raise _Gone("channel message is shorter than its header")
                kind, sid, n = _HDR.unpack_from(msg, 0)
                if n > MAX_PAYLOAD:
                    raise _Gone(f"payload of {n} bytes is over 1 MiB")
                body = msg[_HDR.size :]
                if len(body) != n:
                    raise _Gone("channel message length does not match")
                if kind == DATA:
                    stream = self.streams.get(sid)
                    if stream is not None:
                        try:
                            stream.write(body)
                        except (_Gone, OSError):
                            self._drop(sid, notify=True)
                elif kind == OPEN:
                    self._on_open(sid)
                elif kind == CLOSE:
                    self._drop(sid, notify=False)
                else:
                    raise _Gone(f"unknown channel message type {kind}")
        except _Gone as exc:
            self.reason = self.reason or str(exc)
        except OSError as exc:
            self.reason = self.reason or f"socket: {exc}"
        finally:
            self.shutdown()

    def _watchdog(self) -> None:
        while not self.stop.wait(1.0):
            if time.time() - self.ws.last_io > self.idle_timeout_s:
                self.reason = f"idle for more than {self.idle_timeout_s:.0f}s"
                self.shutdown()
                return

    def _on_open(self, sid: int) -> None:
        # The container side never receives OPEN: only it allocates ids.
        try:
            self.send(CLOSE, sid)
        except (_Gone, OSError):
            pass

    def _drop(self, sid: int, notify: bool) -> None:
        with self.slock:
            stream = self.streams.pop(sid, None)
        if stream is None:
            return
        stream.close()
        if notify and not self.stop.is_set():
            try:
                self.send(CLOSE, sid)
            except (_Gone, OSError):
                pass

    def _relay_stream(self, stream: _Stream, wire: _Wire) -> None:
        """Socket to websocket, until end of file or a broken pipe."""
        try:
            while not self.stop.is_set():
                chunk = wire.recv(self.stop)
                if not chunk:
                    break
                self.send(DATA, stream.sid, chunk)
        except (_Gone, OSError):
            pass
        finally:
            self._drop(stream.sid, notify=True)

    # -- container-side listener --

    def serve_listener(self, lsock: socket.socket) -> None:
        self.listener = lsock
        self.lsel = selectors.DefaultSelector()
        self.lsel.register(lsock, selectors.EVENT_READ)
        self._spawn("qa-channel-accept", self._accept_loop)

    def _accept_loop(self) -> None:
        try:
            while not self.stop.is_set():
                if self.lsel is None or not _poll(self.lsel, _POLL_S):
                    continue
                if self.stop.is_set():
                    break
                try:
                    conn, _ = self.listener.accept()  # type: ignore[union-attr]
                except (OSError, ValueError, AttributeError):
                    if self.stop.is_set():
                        break
                    continue
                self._adopt(conn)
        finally:
            self._close_listener()

    def _adopt(self, conn: socket.socket) -> None:
        stream = None
        try:
            conn.settimeout(None)
            with self.slock:
                if len(self.streams) < MAX_STREAMS and not self.stop.is_set():
                    stream = _Stream(self._new_sid())
                    self.streams[stream.sid] = stream
            if stream is None:
                conn.close()  # over the stream cap: refuse by closing
                return
            wire = _Wire(conn)
            stream.attach(wire)
            self.send(OPEN, stream.sid)  # always before the first DATA
            self._spawn(
                f"qa-channel-stream-{stream.sid}",
                lambda s=stream, w=wire: self._relay_stream(s, w),
            )
        except (_Gone, OSError):
            if stream is not None:
                self._drop(stream.sid, notify=False)
            try:
                conn.close()
            except OSError:
                pass

    def _close_listener(self) -> None:
        lsock, self.listener = self.listener, None
        lsel, self.lsel = self.lsel, None
        if lsock is not None:
            try:
                lsock.close()
            except OSError:
                pass
        if lsel is not None:
            try:
                lsel.close()
            except (OSError, ValueError):
                pass

    # -- shutdown --

    def shutdown(self) -> None:
        """Idempotent, safe from any thread. Sockets close here or in the
        finally of the thread that owns them, never nowhere."""
        with self._down:
            if self.stop.is_set():
                return
            self.stop.set()
        self._close_listener()
        with self.slock:
            streams, self.streams = list(self.streams.values()), {}
        for stream in streams:
            stream.close()
        self.ws.bye()
        self.ws.close()

    def close(self) -> None:
        self.shutdown()
        me = threading.current_thread()
        for t in list(self.threads):
            if t is not me and t.is_alive():
                t.join(timeout=3.0)


class _ClientRelay(_Relay):
    """CLI side: an OPEN means "make a connection to the app for me"."""

    def _on_open(self, sid: int) -> None:
        with self.slock:
            if sid in self.streams:
                return
            if len(self.streams) >= MAX_STREAMS or self.stop.is_set():
                stream = None
            else:
                stream = _Stream(sid)
                self.streams[sid] = stream
        if stream is None:
            try:
                self.send(CLOSE, sid)
            except (_Gone, OSError):
                pass
            return
        self._spawn(f"qa-channel-stream-{sid}", lambda s=stream: self._serve_local(s))

    def _serve_local(self, stream: _Stream) -> None:
        try:
            conn = socket.create_connection(
                ("127.0.0.1", self.local_port), timeout=_CONNECT_TIMEOUT_S
            )
        except OSError:
            self._drop(stream.sid, notify=True)  # nothing is serving that port
            return
        conn.settimeout(None)
        wire = _Wire(conn)
        try:
            stream.attach(wire)
        except (_Gone, OSError):
            wire.close()
            self._drop(stream.sid, notify=True)
            return
        self._relay_stream(stream, wire)


# ── container side ─────────────────────────────────────────────────────────


class ChannelServer:
    """Websocket server on `port`; once a CLI attaches, every connection to
    127.0.0.1:`local_port` inside this machine is relayed to it."""

    def __init__(self, port: int, key: str, local_port: int, idle_timeout_s: float = 300) -> None:
        self.key = key
        self.local_port = local_port
        self.idle_timeout_s = idle_timeout_s
        self._stop = threading.Event()
        self._attached = threading.Event()
        self._relay: _Relay | None = None
        self._lock = threading.Lock()
        self._threads: list[threading.Thread] = []
        self._listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            self._listener.bind(("0.0.0.0", port))
            self._listener.listen(16)
        except OSError as exc:
            self._listener.close()
            raise ChannelError(f"cannot listen on port {port}: {exc}") from exc
        self.port = self._listener.getsockname()[1]
        self._sel = selectors.DefaultSelector()
        self._sel.register(self._listener, selectors.EVENT_READ)
        t = threading.Thread(target=self._listen_loop, name="qa-channel-listen", daemon=True)
        self._threads.append(t)
        t.start()

    # -- public --

    @property
    def attached(self) -> bool:
        relay = self._relay
        return relay is not None and not relay.stop.is_set()

    def wait_for_client(self, timeout: float) -> bool:
        # Polls rather than waiting on the event, so that a second call after
        # a client dropped waits for the RECONNECT, not for the first attach.
        deadline = time.time() + timeout
        while True:
            if self.attached:
                return True
            if self._stop.is_set() or time.time() >= deadline:
                return False
            time.sleep(0.05)

    def close(self) -> None:
        with self._lock:
            self._stop.set()
            relay, self._relay = self._relay, None
        if relay is not None:
            relay.close()
        me = threading.current_thread()
        for t in list(self._threads):
            if t is not me and t.is_alive():
                t.join(timeout=3.0)

    # -- internals --

    def _listen_loop(self) -> None:
        try:
            while not self._stop.is_set():
                if not _poll(self._sel, _POLL_S):
                    continue
                if self._stop.is_set():
                    break
                try:
                    conn, _ = self._listener.accept()
                except (OSError, ValueError):
                    if self._stop.is_set():
                        break
                    continue
                try:
                    self._greet(conn)
                except (ChannelError, OSError):
                    try:
                        conn.close()
                    except OSError:
                        pass
        finally:
            try:
                self._listener.close()
            finally:
                try:
                    self._sel.close()
                except (OSError, ValueError):
                    pass

    def _greet(self, conn: socket.socket) -> None:
        # Deliberately inline in the accept loop: an unauthenticated caller on
        # a public port must never be able to make us spawn a thread. One job
        # has one client, so the serialization costs nothing real.
        conn.settimeout(_CONNECT_TIMEOUT_S)
        try:
            head, rest = _read_head(conn)
        except ChannelError:
            conn.close()
            return
        _, headers = _headers(head)
        ws_key = headers.get("sec-websocket-key", "")
        version = headers.get("sec-websocket-version", "13")
        if "websocket" not in headers.get("upgrade", "").lower() or not ws_key:
            _http_reply(conn, 400, "this port speaks the questline channel websocket")
            conn.close()
            return
        if version != "13":
            _http_reply(conn, 426, "websocket version 13 only")
            conn.close()
            return
        # Auth before anything is relayed, and before we say whether the
        # channel is free: a wrong key learns nothing about the job.
        if not _same_secret(headers.get(AUTH_HEADER.lower(), ""), self.key):
            _http_reply(conn, 401, "channel key rejected")
            conn.close()
            return
        with self._lock:
            if self._stop.is_set():
                _http_reply(conn, 409, "channel is closed")
                conn.close()
                return
            if self.attached:
                _http_reply(conn, 409, "channel already has a client")
                conn.close()
                return
            conn.sendall(
                (
                    "HTTP/1.1 101 Switching Protocols\r\n"
                    "Upgrade: websocket\r\n"
                    "Connection: Upgrade\r\n"
                    f"Sec-WebSocket-Accept: {_accept_token(ws_key)}\r\n\r\n"
                ).encode()
            )
            conn.settimeout(None)
            self._attach(conn, rest)

    def _attach(self, conn: socket.socket, rest: bytes) -> None:
        old, self._relay = self._relay, None
        if old is not None:
            old.shutdown()  # a reconnect replaces the dead relay
        ws = _WebSocket(conn, mask_out=False, prefix=rest)
        lsock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        lsock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            # The same port number as the user's dev server, so the Host
            # header Chrome sends is the one that server expects.
            lsock.bind(("127.0.0.1", self.local_port))
            lsock.listen(MAX_STREAMS)
        except OSError as exc:
            lsock.close()
            ws.bye()
            ws.close()
            raise ChannelError(f"cannot bind 127.0.0.1:{self.local_port}: {exc}") from exc
        relay = _Relay(ws, self.idle_timeout_s, self.local_port)
        relay.start()
        relay.serve_listener(lsock)
        self._relay = relay
        self._attached.set()


# ── CLI side ───────────────────────────────────────────────────────────────


class ChannelClient:
    """Outbound websocket to the container. Every stream it opens is served
    from 127.0.0.1:`local_port` on THIS machine. Nothing listens here."""

    def __init__(self, url: str, key: str, local_port: int, idle_timeout_s: float = 300) -> None:
        parts = urllib.parse.urlsplit(url)
        if parts.scheme not in ("ws", "wss"):
            raise ChannelError(f"channel url must be ws:// or wss://, not {parts.scheme!r}")
        if not parts.hostname:
            raise ChannelError("channel url has no host")
        secure = parts.scheme == "wss"
        port = parts.port or (443 if secure else 80)
        path = parts.path or "/"
        if parts.query:
            path = f"{path}?{parts.query}"
        nonce = base64.b64encode(os.urandom(16)).decode()

        sock = socket.create_connection((parts.hostname, port), timeout=_CONNECT_TIMEOUT_S)
        try:
            if secure:
                sock = ssl.create_default_context().wrap_socket(
                    sock, server_hostname=parts.hostname
                )
            sock.sendall(
                (
                    f"GET {path} HTTP/1.1\r\n"
                    f"Host: {parts.netloc}\r\n"
                    "Upgrade: websocket\r\n"
                    "Connection: Upgrade\r\n"
                    f"Sec-WebSocket-Key: {nonce}\r\n"
                    "Sec-WebSocket-Version: 13\r\n"
                    f"{AUTH_HEADER}: {key}\r\n\r\n"
                ).encode()
            )
            head, rest = _read_head(sock)
            status, headers = _headers(head)
            code = status.split(" ")[1] if len(status.split(" ")) > 1 else "?"
            if code != "101":
                raise ChannelError(f"the channel refused the connection: {status.strip()}")
            if headers.get("sec-websocket-accept", "") != _accept_token(nonce):
                raise ChannelError("the channel returned a bad handshake token")
            sock.settimeout(None)
        except (OSError, ChannelError) as exc:
            try:
                sock.close()
            except OSError:
                pass
            if isinstance(exc, ChannelError):
                raise
            raise ChannelError(f"cannot reach the channel: {exc}") from exc

        self._relay = _ClientRelay(
            _WebSocket(sock, mask_out=True, prefix=rest), idle_timeout_s, local_port
        )
        self._relay.start()

    @property
    def closed(self) -> bool:
        return self._relay.stop.is_set()

    @property
    def reason(self) -> str:
        return self._relay.reason

    def close(self) -> None:
        self._relay.close()


# ── public API ─────────────────────────────────────────────────────────────


def serve_channel(
    port: int, key: str, local_port: int, idle_timeout_s: float = 300
) -> ChannelServer:
    """Container side. Serve the channel websocket on `port` (this is the
    port to hand to `modal.forward`). When a CLI attaches with `key`, bind
    127.0.0.1:`local_port` and relay every connection to it. Returns at
    once; `wait_for_client` blocks for the attach."""
    return ChannelServer(port, key, local_port, idle_timeout_s)


def connect_channel(
    url: str, key: str, local_port: int, idle_timeout_s: float = 300
) -> ChannelClient:
    """CLI side. Attach to the container's channel at `url` and serve what it
    asks for from 127.0.0.1:`local_port` on this machine. The handshake is
    synchronous, so a rejected key raises here; the relay then runs on
    daemon threads."""
    return ChannelClient(url, key, local_port, idle_timeout_s)


# ── self-test ──────────────────────────────────────────────────────────────


def _self_test() -> None:
    import http.server
    import urllib.request

    small = b"questline channel: the byte relay carries bytes.\n" * 96
    big = os.urandom(300 * 1024)  # over 256 KiB, and not compressible

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self) -> None:
            if self.path == "/big":
                body = big
            else:
                if self.path == "/slow":
                    time.sleep(0.4)  # proves the streams really overlap
                body = small
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args) -> None:
            pass

    def channel_threads() -> list[str]:
        return [t.name for t in threading.enumerate() if t.name.startswith("qa-channel")]

    assert not channel_threads(), "the process started with channel threads"

    app = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    app.daemon_threads = True
    app_port = app.server_address[1]
    threading.Thread(target=app.serve_forever, name="test-app", daemon=True).start()

    # In production both sides pass the SAME local_port. Here one process
    # plays both machines, so the container's listener port and the app's
    # port have to differ.
    relay_port = _free_port()
    key = base64.b64encode(os.urandom(18)).decode()
    server = serve_channel(0, key, relay_port, idle_timeout_s=60)
    url = f"ws://127.0.0.1:{server.port}/channel"
    client = None
    try:
        # 5. a wrong key is rejected before anything is relayed
        try:
            connect_channel(url, "not-the-key", app_port, idle_timeout_s=60)
            raise AssertionError("a wrong key was accepted")
        except ChannelError as exc:
            assert "401" in str(exc), f"wrong key gave the wrong error: {exc}"
        assert not server.attached, "a rejected client attached anyway"

        client = connect_channel(url, key, app_port, idle_timeout_s=60)
        assert server.wait_for_client(10), "the client never attached"
        assert server.attached and not client.closed

        # 4. concurrent requests through the container-side listener
        results: dict[int, bytes] = {}
        errors: list[str] = []

        def fetch(n: int, path: str, into: dict) -> None:
            try:
                with urllib.request.urlopen(
                    f"http://127.0.0.1:{relay_port}{path}", timeout=30
                ) as resp:
                    into[n] = resp.read()
            except Exception as exc:  # noqa: BLE001 - the test wants the text
                errors.append(f"{path} #{n}: {exc!r}")

        started = time.time()
        workers = [
            threading.Thread(target=fetch, args=(n, "/slow", results), name=f"test-get-{n}")
            for n in range(6)
        ]
        for w in workers:
            w.start()
        for w in workers:
            w.join(timeout=30)
        elapsed = time.time() - started
        assert not errors, f"concurrent requests failed: {errors}"
        assert len(results) == 6, f"got {len(results)} of 6 responses"
        for n, body in results.items():
            assert body == small, f"response {n} does not match ({len(body)} bytes)"
        assert elapsed < 1.6, f"the 6 requests serialized ({elapsed:.2f}s)"

        # 6. a body over 256 KiB round-trips byte for byte
        heavy: dict[int, bytes] = {}
        fetch(0, "/big", heavy)
        assert not errors, f"the large body failed: {errors}"
        assert heavy[0] == big, "the large body came back changed"

        # 4. clean shutdown from the CLI end reaches the container
        client.close()
        assert client.closed
        for _ in range(100):
            if not server.attached:
                break
            time.sleep(0.05)
        assert not server.attached, "the container kept the channel after the CLI left"
    finally:
        if client is not None:
            client.close()
        server.close()
        app.shutdown()
        app.server_close()

    for _ in range(100):
        if not channel_threads():
            break
        time.sleep(0.05)
    assert not channel_threads(), f"threads leaked: {channel_threads()}"

    print("channel self-test ok")


if __name__ == "__main__":
    _self_test()
