"""Lean WebSocket client for the Polymarket market channel.

The market channel sends 800+ small text frames a second. Through the websockets library each frame costs a
parser generator step, a future and a task wakeup, and that was a large part of the monitor's CPU. This
client owns its socket: it parses frames where they land and gives the caller every complete message of one
read as one list, in a plain function call.

With `coalesce_s` it stops watching the socket for that long after each read, so the frames of a burst come
in one read (the first frame after a quiet spell is not delayed). `drain()` reads what has arrived at once,
without waiting for the next read: call it before a decision that uses the books.

It does only what this feed needs: client side, ws:// or wss://, no extensions, text and binary messages
(fragmented or not), ping/pong keepalive and the close handshake. It has no proxy support: the caller uses
the websockets library when a proxy is set. It needs a selector event loop (the default on Linux and macOS).
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
import os
import socket
import ssl
import sys
import time
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)

_ACCEPT_GUID = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
OP_CONT, OP_TEXT, OP_BINARY, OP_CLOSE, OP_PING, OP_PONG = 0x0, 0x1, 0x2, 0x8, 0x9, 0xA
_USER_AGENT = f"Python/{sys.version_info.major}.{sys.version_info.minor} market-socket"
_READ_SIZE = 262144
# OpenSSL up to 3.1 takes one record at a time from the input BIO (Python never turns on read-ahead), so when
# neither the BIO nor the SSL object holds data, another read could only raise SSLWantReadError. Other
# libraries and versions are not checked: there the TLS read goes on until that error.
_TLS_READ_PENDING_ONLY = ssl.OPENSSL_VERSION.startswith("OpenSSL ") and ssl.OPENSSL_VERSION_INFO[:2] < (3, 2)


class MarketSocketError(Exception):
    """The connection could not open, or the server broke the protocol."""


class MarketSocketRejected(MarketSocketError):
    """The server answered the opening handshake with something other than a WebSocket upgrade."""

    def __init__(self, message: str, status: Optional[int] = None) -> None:
        super().__init__(message)
        self.status = status

    @property
    def busy(self) -> bool:
        """The server is busy or limits connections (429, 5xx): a later try of the same request can work."""
        return self.status is not None and (self.status == 429 or 500 <= self.status < 600)


# One default TLS context for every connection: making one loads the CA store, about 20 ms of the event loop.
_client_context: Optional[ssl.SSLContext] = None
# Addresses by (host, port), kept a short time: a reconnect after a server close then needs no DNS lookup (it goes
# through the default executor, which other work can keep busy).
_ADDRESS_SECONDS = 60.0
_addresses: Dict[Tuple[str, int], Tuple[float, List[Any]]] = {}
# Lookups in flight by (host, port): connections that open together share one, and a lookup that hangs (the resolver
# does not answer) holds one executor thread, not one for each attempt of each connection.
_lookups: Dict[Tuple[str, int], "asyncio.Task[List[Any]]"] = {}


def _default_context() -> ssl.SSLContext:
    global _client_context
    if _client_context is None:
        context = ssl.create_default_context()
        context.set_alpn_protocols(["http/1.1"])
        _client_context = context
    return _client_context


async def _addresses_of(loop: asyncio.AbstractEventLoop, host: str, port: int) -> List[Any]:
    key = (host, port)
    cached = _addresses.get(key)
    if cached is not None and time.monotonic() - cached[0] < _ADDRESS_SECONDS:
        return cached[1]
    lookup = _lookups.get(key)
    if lookup is None or lookup.get_loop() is not loop:
        lookup = loop.create_task(loop.getaddrinfo(host, port, type=socket.SOCK_STREAM))
        _lookups[key] = lookup

        def done(task: "asyncio.Task[List[Any]]") -> None:
            if _lookups.get(key) is task:
                del _lookups[key]
            # Also when every waiter gave up (open timeout): the result is kept, and an error counts as seen.
            if not task.cancelled() and task.exception() is None:
                _addresses[key] = (time.monotonic(), task.result())

        lookup.add_done_callback(done)
    return await asyncio.shield(lookup)


def _mask(payload: bytes, key: bytes) -> bytes:
    n = len(payload)
    if not n:
        return payload
    keys = (key * (n // 4 + 1))[:n]
    return (int.from_bytes(payload, "big") ^ int.from_bytes(keys, "big")).to_bytes(n, "big")


def encode_frame(opcode: int, payload: bytes, mask_key: Optional[bytes] = None) -> bytes:
    """One final client frame, masked as RFC 6455 requires of clients."""
    key = mask_key if mask_key is not None else os.urandom(4)
    n = len(payload)
    if n < 126:
        head = bytes((0x80 | opcode, 0x80 | n))
    elif n < 65536:
        head = bytes((0x80 | opcode, 0x80 | 126)) + n.to_bytes(2, "big")
    else:
        head = bytes((0x80 | opcode, 0x80 | 127)) + n.to_bytes(8, "big")
    return head + key + _mask(payload, key)


class MarketSocket:
    """One client connection. Open it with `await MarketSocket.open(url, on_messages)`.

    `on_messages(list)` gets the complete messages (str for text, bytes for binary) of each read, in order.
    `wait_closed()` returns when the connection has ended; `close_code` and `close_reason` then say how
    (1006 when it dropped without a close frame).
    """

    def __init__(
        self,
        url: str,
        on_messages: Callable[[List[Any]], None],
        *,
        coalesce_s: float = 0.0,
        ping_interval: Optional[float] = 30.0,
        ping_timeout: Optional[float] = 10.0,
        text_ping_interval: Optional[float] = None,
        max_message: int = 32 * 1024 * 1024,
        ssl_context: Optional[ssl.SSLContext] = None,
    ) -> None:
        parts = urlsplit(url)
        if parts.scheme not in ("ws", "wss") or not parts.hostname:
            raise ValueError(f"not a ws:// or wss:// URL: {url}")
        self.secure = parts.scheme == "wss"
        self.host = parts.hostname
        self.port = parts.port or (443 if self.secure else 80)
        self.resource = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
        self._ssl_context = ssl_context
        if self.secure and self._ssl_context is None:
            self._ssl_context = _default_context()
        self._on_messages = on_messages
        self._coalesce_s = max(float(coalesce_s or 0.0), 0.0)
        self._ping_interval = ping_interval
        self._ping_timeout = ping_timeout
        self._text_ping_interval = text_ping_interval
        self._max_message = max_message
        self._key = base64.b64encode(os.urandom(16))

        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._sock: Optional[socket.socket] = None
        self._fd = -1
        self._tls: Optional[ssl.SSLObject] = None
        self._tls_in: Optional[ssl.MemoryBIO] = None
        self._tls_out: Optional[ssl.MemoryBIO] = None
        self._state = "connecting"  # connecting -> open -> closed
        self._buf = bytearray()
        # Every socket and TLS read lands here and is copied out at once, so a read allocates nothing.
        self._rbuf = bytearray(_READ_SIZE)
        self._rview = memoryview(self._rbuf)
        self._wbuf = bytearray()
        self._fragments: Optional[List[bytes]] = None
        self._fragment_opcode = OP_TEXT
        self._fragment_size = 0
        self._closed: Optional[asyncio.Future] = None
        self._watching = False
        self._resume_handle: Optional[asyncio.TimerHandle] = None
        self._ping_handle: Optional[asyncio.TimerHandle] = None
        self._text_ping_handle: Optional[asyncio.TimerHandle] = None
        self._pong_handle: Optional[asyncio.TimerHandle] = None
        self._ping_payload = b""
        self.close_code: Optional[int] = None
        self.close_reason = ""
        self.reads = 0
        self.messages = 0

    # --- opening -------------------------------------------------------------------------------------------

    @classmethod
    async def open(
        cls,
        url: str,
        on_messages: Callable[[List[Any]], None],
        *,
        open_timeout: float = 10.0,
        **kwargs: Any,
    ) -> "MarketSocket":
        sock = cls(url, on_messages, **kwargs)
        sock._loop = asyncio.get_running_loop()
        sock._closed = sock._loop.create_future()
        try:
            await asyncio.wait_for(sock._open(), open_timeout)
        except BaseException:
            sock._lost(None)
            raise
        return sock

    async def _open(self) -> None:
        loop = self._loop
        key = (self.host, self.port)
        infos = await _addresses_of(loop, self.host, self.port)
        error: Optional[BaseException] = None
        for family, type_, proto, _, address in infos:
            sock = socket.socket(family, type_, proto)
            sock.setblocking(False)
            try:
                await loop.sock_connect(sock, address)
            except OSError as exc:
                sock.close()
                error = exc
                continue
            self._sock = sock
            break
        if self._sock is None:
            _addresses.pop(key, None)                    # look the name up again next time
            raise error or OSError(f"could not connect to {self.host}:{self.port}")
        self._fd = self._sock.fileno()
        self._sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)

        if self.secure:
            self._tls_in, self._tls_out = ssl.MemoryBIO(), ssl.MemoryBIO()
            self._tls = self._ssl_context.wrap_bio(self._tls_in, self._tls_out, server_hostname=self.host)
            while True:
                try:
                    self._tls.do_handshake()
                    break
                except ssl.SSLWantReadError:
                    await self._send_tls_out()
                    await self._recv_into_tls()
            await self._send_tls_out()

        host = self.host if self.port == (443 if self.secure else 80) else f"{self.host}:{self.port}"
        request = (
            f"GET {self.resource} HTTP/1.1\r\n"
            f"Host: {host}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {self._key.decode()}\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            f"User-Agent: {_USER_AGENT}\r\n"
            "\r\n"
        ).encode()
        if self._tls is not None:
            self._tls.write(request)
            await self._send_tls_out()
        else:
            await loop.sock_sendall(self._sock, request)

        while True:
            end = self._buf.find(b"\r\n\r\n")
            if end >= 0:
                break
            if len(self._buf) > 65536:
                raise MarketSocketRejected("opening handshake response is too long")
            if self._tls is not None:
                await self._recv_into_tls()
                self._tls_read()
            else:
                data = await loop.sock_recv(self._sock, 65536)
                if not data:
                    raise MarketSocketError("connection closed during the opening handshake")
                self._buf += data
        head = bytes(self._buf[:end]).decode("latin-1")
        del self._buf[: end + 4]
        self._check_upgrade(head)

        self._state = "open"
        self._schedule_ping()
        self._schedule_text_ping()
        self._watch()
        if self._buf:
            self._parse_frames()

    async def _send_tls_out(self) -> None:
        data = self._tls_out.read()
        if data:
            await self._loop.sock_sendall(self._sock, data)

    async def _recv_into_tls(self) -> None:
        data = await self._loop.sock_recv(self._sock, 65536)
        if not data:
            raise MarketSocketError("connection closed during the opening handshake")
        self._tls_in.write(data)

    def _check_upgrade(self, head: str) -> None:
        lines = head.split("\r\n")
        status = lines[0].split(" ", 2)
        if len(status) < 2 or status[1] != "101":
            code = int(status[1]) if len(status) >= 2 and status[1].isdigit() else None
            raise MarketSocketRejected(f"server refused the WebSocket upgrade: {lines[0][:200]}", status=code)
        headers = {}
        for line in lines[1:]:
            name, _, value = line.partition(":")
            headers[name.strip().lower()] = value.strip()
        accept = base64.b64encode(hashlib.sha1(self._key + _ACCEPT_GUID).digest()).decode()
        if headers.get("sec-websocket-accept") != accept:
            raise MarketSocketRejected("server sent a wrong Sec-WebSocket-Accept")
        if headers.get("sec-websocket-extensions"):
            raise MarketSocketRejected("server chose a WebSocket extension this client did not offer")

    # --- reading -------------------------------------------------------------------------------------------

    def _watch(self) -> None:
        self._resume_handle = None
        if self._state == "open" and not self._watching:
            self._loop.add_reader(self._fd, self._on_readable)
            self._watching = True

    def _on_readable(self) -> None:
        self._read()
        if self._coalesce_s and self._watching and self._state == "open":
            self._loop.remove_reader(self._fd)
            self._watching = False
            self._resume_handle = self._loop.call_later(self._coalesce_s, self._watch)

    def drain(self) -> None:
        """Read and hand over every frame that has already arrived (between coalesced reads)."""
        if self._state == "open":
            self._read()

    def _read(self) -> None:
        received = False
        try:
            while True:
                try:
                    n = self._sock.recv_into(self._rbuf)
                except (BlockingIOError, InterruptedError):
                    break
                if not n:
                    if received:
                        self._take_received()
                    self._lost(None)
                    return
                received = True
                if self._tls is not None:
                    self._tls_in.write(self._rview[:n])
                else:
                    self._buf += self._rview[:n]
                if n < _READ_SIZE:
                    break
            if received:
                self._take_received()
        except Exception as exc:
            self._fail(exc)

    def _take_received(self) -> None:
        if self._tls is not None:
            self._tls_read()
            self._flush_tls()
        if self._buf and self._state == "open":
            self._parse_frames()

    def _tls_read(self) -> None:
        """Append to the buffer all the plaintext the TLS input can give now."""
        tls, tls_in = self._tls, self._tls_in
        while not _TLS_READ_PENDING_ONLY or tls_in.pending or tls.pending():
            try:
                n = tls.read(_READ_SIZE, self._rbuf)
            except (ssl.SSLWantReadError, ssl.SSLZeroReturnError):
                break
            if not n:
                break
            self._buf += self._rview[:n]

    def _parse_frames(self) -> None:
        out: List[Any] = []
        try:
            self._parse_into(out)
        finally:
            if out:
                self.reads += 1
                self.messages += len(out)
                try:
                    self._on_messages(out)
                except Exception:
                    logger.exception("Market socket message handler failed")

    def _parse_into(self, out: List[Any]) -> None:
        """Move every complete message at the front of the buffer to `out` (a protocol error raises, after
        the messages before it are in `out`)."""
        buf = self._buf
        n = len(buf)
        pos = 0
        while n - pos >= 2 and self._state == "open":
            b0 = buf[pos]
            b1 = buf[pos + 1]
            length = b1 & 0x7F
            start = pos + 2
            if length == 126:
                if n - pos < 4:
                    break
                length = (buf[pos + 2] << 8) | buf[pos + 3]
                start = pos + 4
            elif length == 127:
                if n - pos < 10:
                    break
                length = int.from_bytes(buf[pos + 2 : pos + 10], "big")
                start = pos + 10
            if b1 & 0x80:
                raise MarketSocketError("the server masked a frame")
            if b0 & 0x70:
                raise MarketSocketError("a frame has reserved bits set")
            if length > self._max_message:
                raise MarketSocketError(f"a frame of {length} bytes is over the limit")
            end = start + length
            if end > n:
                break
            pos = end
            if b0 == 0x81 and self._fragments is None:  # final text frame: nearly every frame of this feed
                text = buf[start:end].decode("utf-8")
                if text != "PONG":                       # the answer to our text PING
                    out.append(text)
                continue
            self._frame(b0 & 0x80, b0 & 0x0F, bytes(buf[start:end]), out)
        if pos:
            del buf[:pos]

    def _frame(self, fin: int, opcode: int, payload: bytes, out: List[Any]) -> None:
        if opcode >= 0x8:
            if not fin or len(payload) > 125:
                raise MarketSocketError("a control frame is fragmented or too long")
            if opcode == OP_PING:
                self._send_frame(OP_PONG, payload)
            elif opcode == OP_PONG:
                self._on_pong(payload)
            elif opcode == OP_CLOSE:
                self._on_close_frame(payload)
            else:
                raise MarketSocketError(f"unknown control opcode {opcode}")
            return
        if opcode == OP_CONT:
            if self._fragments is None:
                raise MarketSocketError("a continuation frame has no message to continue")
            self._fragments.append(payload)
            self._fragment_size += len(payload)
        elif opcode in (OP_TEXT, OP_BINARY):
            if self._fragments is not None:
                raise MarketSocketError("a new message started inside a fragmented one")
            self._fragments = [payload]
            self._fragment_opcode = opcode
            self._fragment_size = len(payload)
        else:
            raise MarketSocketError(f"unknown data opcode {opcode}")
        if self._fragment_size > self._max_message:
            raise MarketSocketError("a message is over the size limit")
        if fin:
            data = b"".join(self._fragments)
            self._fragments = None
            out.append(data.decode("utf-8") if self._fragment_opcode == OP_TEXT else data)

    # --- keepalive and closing -----------------------------------------------------------------------------

    def _schedule_ping(self) -> None:
        if self._ping_interval and self._state == "open":
            self._ping_handle = self._loop.call_later(self._ping_interval, self._send_ping)

    def _schedule_text_ping(self) -> None:
        if self._text_ping_interval and self._state == "open":
            self._text_ping_handle = self._loop.call_later(self._text_ping_interval, self._send_text_ping)

    def _send_text_ping(self) -> None:
        """The market channel wants a text "PING" from the client; a quiet connection without one is closed with
        1008 "no ping received" (the ping frames above do not count)."""
        self._text_ping_handle = None
        if self._state != "open":
            return
        self._send_frame(OP_TEXT, b"PING")
        self._schedule_text_ping()

    def _send_ping(self) -> None:
        self._ping_handle = None
        if self._state != "open":
            return
        self._ping_payload = os.urandom(4)
        self._send_frame(OP_PING, self._ping_payload)
        if self._ping_timeout:
            self._pong_handle = self._loop.call_later(self._ping_timeout, self._ping_timed_out)
        else:
            self._schedule_ping()

    def _on_pong(self, payload: bytes) -> None:
        if self._pong_handle is not None and payload == self._ping_payload:
            self._pong_handle.cancel()
            self._pong_handle = None
            self._schedule_ping()

    def _ping_timed_out(self) -> None:
        self._pong_handle = None
        if self.close_code is None:
            self.close_code, self.close_reason = 1011, "keepalive ping timeout"
        self._lost(None)

    def _on_close_frame(self, payload: bytes) -> None:
        code, reason = 1005, ""
        if len(payload) >= 2:
            code = int.from_bytes(payload[:2], "big")
            reason = payload[2:].decode("utf-8", "replace")
        if self.close_code is None:
            self.close_code, self.close_reason = code, reason
        self._send_frame(OP_CLOSE, payload[:2])
        self._lost(None)

    def _fail(self, exc: BaseException) -> None:
        if self.close_code is None:
            self.close_code, self.close_reason = 1002, str(exc)[:200]
        logger.warning("Market socket error: %s", exc)
        self._lost(exc)

    async def close(self, code: int = 1000) -> None:
        """Send a close frame and end the connection."""
        if self._state == "open":
            if self.close_code is None:
                self.close_code = code
            self._send_frame(OP_CLOSE, code.to_bytes(2, "big"))
        self._lost(None)

    def abort(self) -> None:
        self._lost(None)

    async def wait_closed(self) -> None:
        await asyncio.shield(self._closed)

    @property
    def is_open(self) -> bool:
        return self._state == "open"

    def _lost(self, exc: Optional[BaseException]) -> None:
        if self._state == "closed":
            return
        self._state = "closed"
        for name in ("_resume_handle", "_ping_handle", "_pong_handle", "_text_ping_handle"):
            handle = getattr(self, name)
            if handle is not None:
                handle.cancel()
                setattr(self, name, None)
        if self._sock is not None:
            if self._watching:
                self._loop.remove_reader(self._fd)
                self._watching = False
            if self._wbuf:
                self._loop.remove_writer(self._fd)
                self._wbuf.clear()
            self._sock.close()
        if self.close_code is None:
            self.close_code, self.close_reason = 1006, str(exc or "connection dropped")[:200]
        if self._closed is not None and not self._closed.done():
            self._closed.set_result(None)

    # --- writing -------------------------------------------------------------------------------------------

    async def send(self, message: Any) -> None:
        """Send one text (str) or binary message."""
        if self._state != "open":
            raise MarketSocketError("the connection is not open")
        if isinstance(message, str):
            self._send_frame(OP_TEXT, message.encode("utf-8"))
        else:
            self._send_frame(OP_BINARY, bytes(message))

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        if self._state != "open" or self._sock is None:
            return
        data = encode_frame(opcode, payload)
        if self._tls is not None:
            self._tls.write(data)
            self._flush_tls()
        else:
            self._send_raw(data)

    def _flush_tls(self) -> None:
        data = self._tls_out.read()
        if data:
            self._send_raw(data)

    def _send_raw(self, data: bytes) -> None:
        if self._wbuf:
            self._wbuf += data
            return
        try:
            sent = self._sock.send(data)
        except (BlockingIOError, InterruptedError):
            sent = 0
        except OSError as exc:
            self._lost(exc)
            return
        if sent < len(data):
            self._wbuf += data[sent:]
            self._loop.add_writer(self._fd, self._on_writable)

    def _on_writable(self) -> None:
        try:
            sent = self._sock.send(self._wbuf)
        except (BlockingIOError, InterruptedError):
            return
        except OSError as exc:
            self._lost(exc)
            return
        del self._wbuf[:sent]
        if not self._wbuf:
            self._loop.remove_writer(self._fd)
