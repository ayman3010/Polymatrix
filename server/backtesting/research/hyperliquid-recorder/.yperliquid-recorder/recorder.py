"""Always-on Binance market-data recorder.

Records raw trades and best bid/ask changes (bookTicker) for spot and USDT-M perpetuals, with a local receive
timestamp on every message. With --depth it also records the order-book diffs (depth@100ms) and periodic REST
snapshots so the book can be rebuilt; depth is off by default from 2026-11-18 (no test uses it). Output is gzip JSON lines rotated hourly:

    <root>/<YYYY-MM-DD>/<market>_<symbol>_<kind>_<YYYYMMDDTHH>_<run>.jsonl.gz

Each line is {"r": <local receive time, unix microseconds>, "d": <payload>}.
Files still being written end in ".part"; only files without it are complete.
Gzip is sync-flushed every few seconds, so even a ".part" left by a crash or
power loss is readable up to its last flush.

Capture gaps are written to the hourly "meta_events" files: process start and
stop, every disconnect/reconnect, sequence breaks in trade ids or depth update
ids, stalls, snapshot failures and low-disk pauses. A minute heartbeat with
message counts is written there too, so a missing heartbeat means the process
or machine was down.

No dependency outside the stdlib. With `uvloop` installed it runs on uvloop, which costs less CPU.
"""

import argparse
import asyncio
import base64
import gzip
import hashlib
import json
import logging
import os
import re
import shutil
import signal
import ssl
import sys
import time
import urllib.parse
import urllib.request
import zlib

# From 2026-11-18 (owner decision): SOL, XRP and HYPE stopped, no test uses them. SOL and XRP were recorded from
# Oct 2026, HYPE from 2026-11-14 to 2026-11-18.
SYMBOLS = ["BTCUSDT", "ETHUSDT", "DOGEUSDT", "BNBUSDT"]
MARKETS = {
    "spot": {
        "ws": "wss://stream.binance.com:9443/stream?streams=",
        "rest": "https://api.binance.com/api/v3/depth?symbol={sym}&limit=1000",
    },
    "perp": {
        "ws": "wss://fstream.binance.com/stream?streams=",
        "rest": "https://fapi.binance.com/fapi/v1/depth?symbol={sym}&limit=1000",
    },
}
FLUSH_SECONDS = 5
SNAPSHOT_SECONDS = 600
SNAPSHOT_FIRST_SECONDS = 2  # after the connect, so the first snapshots overlap the diff stream
SNAPSHOT_SPACING_SECONDS = 1  # between the symbols of a round
GAP_SNAPSHOT_DELAY_SECONDS = 2  # after a break in a symbol's depth ids, wait this long, then snapshot that symbol
GAP_SNAPSHOT_MIN_SECONDS = 10  # and leave at least this long between such early snapshots
STALL_SECONDS = 30
RECONNECT_AFTER_SECONDS = 23 * 3600  # Binance drops connections at 24h
HEARTBEAT_SECONDS = 60
OPEN_TIMEOUT_SECONDS = 15
MAX_MESSAGE_BYTES = 2**24
SSL_CONTEXT = None  # None: the default context, which checks the certificate

log = logging.getLogger("binance-recorder")

# Binance sends each combined-stream message as compact JSON with a fixed envelope and key order (checked live on
# Oct 16 2026: every message equals json.dumps(json.loads(raw), separators=(",", ":"))). So the ids are read from
# the head of the message and the stored payload is the "data" text as it came: the same bytes the parse and
# re-dump gave. A message in any other shape goes through the full JSON parse, as before.
_INT = rb"-?(?:0|[1-9][0-9]*)"  # a JSON integer
# Groups: 1 stream, 2 the "{" that opens "data", 3 symbol, then 4 trade id, or 4 U, 5 u, 6 pu (perp only).
_TRADE = re.compile(rb'\{"stream":"([^"\\]*)","data":(\{)"e":"trade","E":' + _INT + rb',(?:"T":' + _INT + rb',)?'
                    rb'"s":"([^"\\]*)","t":(' + _INT + rb'),')
_DEPTH = re.compile(rb'\{"stream":"([^"\\]*)","data":(\{)"e":"depthUpdate","E":' + _INT + rb',(?:"T":' + _INT
                    + rb',)?"s":"([^"\\]*)",(?:"ps":"[^"\\]*",)?"U":(' + _INT + rb'),"u":(' + _INT + rb'),'
                    rb'(?:"pu":(' + _INT + rb'),)?')
# Best bid and ask on each change (spot: {"u":..,"s":..}; perp: {"e":"bookTicker","u":..,"s":..}). Groups: 1 stream,
# 2 the "{" that opens "data", 3 update id, 4 symbol. No gap check: the update ids of bookTicker are not consecutive.
_BOOK = re.compile(rb'\{"stream":"([^"\\]*@bookTicker)","data":(\{)(?:"e":"bookTicker",)?"u":(' + _INT + rb'),'
                   rb'"s":"([^"\\]*)",')


def now_us():
    return time.time_ns() // 1000


class Writer:
    """Hourly gzip files, one per (market, symbol, kind)."""

    def __init__(self, root, run_id, min_free_gb):
        self.root = root
        self.run_id = run_id
        self.min_free = min_free_gb * 1e9
        self.files = {}  # key -> (hour, path, gzipfile)
        self.paused = False
        self._hour = (0, 0, "")  # [start, end) in seconds and the "%Y%m%dT%H" name of the last hour written

    def _open(self, key, hour):
        day = f"{hour[:4]}-{hour[4:6]}-{hour[6:8]}"
        os.makedirs(os.path.join(self.root, day), exist_ok=True)
        path = os.path.join(self.root, day, f"{key}_{hour}_{self.run_id}.jsonl.gz.part")
        return path, gzip.open(path, "ab", compresslevel=6)

    def _close(self, key):
        _, path, fh = self.files.pop(key)
        fh.close()
        os.rename(path, path[: -len(".part")])

    def write(self, key, recv_us, payload, force=False):
        if self.paused and not force:
            return
        seconds = recv_us / 1e6
        start, end, hour = self._hour
        if not start <= seconds < end:
            # gmtime floors the seconds, so every time in [start, end) has this hour's name.
            start = int(seconds // 3600) * 3600
            hour = time.strftime("%Y%m%dT%H", time.gmtime(seconds))
            self._hour = (start, start + 3600, hour)
        cur = self.files.get(key)
        if cur and cur[0] != hour:
            self._close(key)
            cur = None
        if cur is None:
            path, fh = self._open(key, hour)
            cur = self.files[key] = (hour, path, fh)
        cur[2].write(b'{"r":%d,"d":%s}\n' % (recv_us, payload))

    def flush(self):
        for _, _, fh in self.files.values():
            fh.flush(zlib.Z_SYNC_FLUSH)

    def rotate_idle(self):
        """Close files whose hour has passed even if no new message arrived."""
        hour = time.strftime("%Y%m%dT%H", time.gmtime())
        for key in [k for k, v in self.files.items() if v[0] != hour]:
            self._close(key)

    def close_all(self):
        for key in list(self.files):
            self._close(key)

    def free_bytes(self):
        return shutil.disk_usage(self.root).free


def finalize_leftovers(root):
    """Rename ".part" files left by a previous crashed run (they are readable up to their last flush)."""
    n = 0
    for dirpath, _, names in os.walk(root):
        for name in names:
            if name.endswith(".jsonl.gz.part"):
                p = os.path.join(dirpath, name)
                os.rename(p, p[: -len(".part")])
                n += 1
    return n


# ---- websocket client ------------------------------------------------------------------------------------------------

class SocketError(Exception):
    """The server broke the websocket protocol (RFC 6455) or the handshake."""


class Socket(asyncio.Protocol):
    """A websocket client that only reads: the transport's callback parses the frames and gives each message to
    `on_message` (bytes for a text message in ASCII or a binary one, str for other text), with no task switch and
    no queue. Messages that come before `on_message` is set wait in `pending`. It answers pings and the server's
    close, and inflates permessage-deflate (RFC 7692) messages.

    `closed` gets the reason the socket ended, an exception: the server closed it, the connection was lost, a frame
    broke the protocol, or `on_message` raised (then the socket is aborted and nothing after it is read).
    """

    def __init__(self, host, path):
        self.key = base64.b64encode(os.urandom(16))
        self.request = (b"GET %s HTTP/1.1\r\nHost: %s\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                        b"Sec-WebSocket-Key: %s\r\nSec-WebSocket-Version: 13\r\n"
                        b"Sec-WebSocket-Extensions: permessage-deflate; client_max_window_bits\r\n"
                        b"User-Agent: binance-recorder\r\n\r\n") % (path.encode(), host.encode(), self.key)
        self.pending = []
        self.on_message = self.pending.append
        self.max_size = MAX_MESSAGE_BYTES
        loop = asyncio.get_running_loop()
        self.opened = loop.create_future()   # result: None, or the exception that ended the handshake
        self.closed = loop.create_future()   # result: the exception that ended the socket
        self.transport = None
        self.head = b""          # the handshake answer until it is whole
        self.buf = b""           # the start of a frame that is not whole yet
        self.inflate = None      # permessage-deflate: (window bits, the decompressor kept between messages or None)
        self.parts = None        # the frames of a fragmented message: [opcode, compressed, frame payloads...]

    # -- asyncio callbacks

    def connection_made(self, transport):
        self.transport = transport
        transport.write(self.request)

    def data_received(self, data):
        try:
            if self.head is not None:
                data = self._handshake(data)
                if not data:
                    return
            if self.buf:
                data = self.buf + data
            self.buf = self._frames(data)
        except Exception as exc:
            self._end(exc, abort=True)

    def eof_received(self):
        return None              # close the transport

    def connection_lost(self, exc):
        self._end(exc or ConnectionError("the connection was closed"))

    # -- opening handshake

    def _handshake(self, data):
        """Read the server's answer; return the bytes after it (frames), or b"" until it is whole."""
        head = self.head + data
        end = head.find(b"\r\n\r\n")
        if end < 0:
            if len(head) > 65536:
                raise SocketError("handshake answer over 64 KiB")
            self.head = head
            return b""
        self.head = None
        lines = head[:end].decode("iso-8859-1").split("\r\n")
        status = lines[0].split(" ", 2)
        if len(status) < 2 or status[1] != "101":
            raise SocketError(f"handshake answer: {lines[0][:200]}")
        headers = {}
        for line in lines[1:]:
            name, sep, value = line.partition(":")
            if not sep:
                raise SocketError(f"bad header line: {line[:200]}")
            name, value = name.strip().lower(), value.strip()
            headers[name] = f"{headers[name]}, {value}" if name in headers else value
        if headers.get("upgrade", "").lower() != "websocket":
            raise SocketError(f"Upgrade: {headers.get('upgrade')}")
        if "upgrade" not in [t.strip().lower() for t in headers.get("connection", "").split(",")]:
            raise SocketError(f"Connection: {headers.get('connection')}")
        accept = base64.b64encode(hashlib.sha1(self.key + b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11").digest())
        if headers.get("sec-websocket-accept", "").encode() != accept:
            raise SocketError("Sec-WebSocket-Accept does not match the key")
        if headers.get("sec-websocket-protocol"):
            raise SocketError("a subprotocol was not asked for")
        if headers.get("sec-websocket-extensions"):
            self.inflate = _deflate_params(headers["sec-websocket-extensions"])
        self.opened.set_result(None)
        return head[end + 4:]

    # -- frames

    def _frames(self, buf):
        """Read the whole frames in buf; return the rest (the start of the next frame)."""
        pos, size = 0, len(buf)
        while size - pos >= 2:
            b0, n = buf[pos], buf[pos + 1]
            h = pos + 2
            if n > 125:
                if n & 0x80:
                    raise SocketError("masked frame from the server")
                if n == 126:
                    if size - h < 2:
                        break
                    n, h = int.from_bytes(buf[h:h + 2], "big"), h + 2
                else:
                    if size - h < 8:
                        break
                    n, h = int.from_bytes(buf[h:h + 8], "big"), h + 8
                if n > self.max_size:
                    raise SocketError(f"frame of {n} bytes, over the {self.max_size} limit")
            end = h + n
            if end > size:
                break
            pos = end
            if (b0 == 0xC1 or b0 == 0x81) and self.parts is None:    # a whole text message, as most are
                payload = buf[h:end] if b0 == 0x81 else self._inflate(buf[h:end])
                self.on_message(payload if payload.isascii() else payload.decode())
            else:
                self._frame(b0, buf[h:end])
        return buf[pos:] if pos < size else b""

    def _frame(self, b0, payload):
        fin, compressed, op = b0 & 0x80, b0 & 0x40, b0 & 0x0F
        if b0 & 0x30:
            raise SocketError("reserved bits set")
        if op >= 8:
            if not fin or compressed or len(payload) > 125:
                raise SocketError("bad control frame")
            if op == 9:
                self._send(0xA, payload)                        # pong
            elif op == 8:
                self._closed_by_server(payload)
            elif op != 10:
                raise SocketError(f"unknown opcode {op}")
            return
        if op == 0:
            if self.parts is None or compressed:
                raise SocketError("bad continuation frame")
            self.parts.append(payload)
            if sum(len(p) for p in self.parts[2:]) > self.max_size:
                raise SocketError(f"message over the {self.max_size} limit")
            if fin:
                (op, compressed), payload, self.parts = self.parts[:2], b"".join(self.parts[2:]), None
                self._message(op, compressed, payload)
        elif op in (1, 2):
            if self.parts is not None:
                raise SocketError("new message inside a fragmented one")
            if fin:
                self._message(op, compressed, payload)
            else:
                self.parts = [op, compressed, payload]
        else:
            raise SocketError(f"unknown opcode {op}")

    def _message(self, op, compressed, payload):
        if compressed:
            payload = self._inflate(payload)
        if op == 1 and not payload.isascii():
            payload = payload.decode()                         # checks the UTF-8, as websockets did
        self.on_message(payload)

    def _inflate(self, payload):
        if self.inflate is None:
            raise SocketError("compressed frame without permessage-deflate")
        bits, keep = self.inflate
        d = keep or zlib.decompressobj(-bits)
        payload = d.decompress(payload + b"\x00\x00\xff\xff", self.max_size + 1)
        if len(payload) > self.max_size or d.unconsumed_tail:
            raise SocketError(f"message over the {self.max_size} limit")
        return payload

    def _send(self, op, payload):
        """Send a control frame (masked, as a client must)."""
        if self.transport is None or self.transport.is_closing():
            return
        mask = os.urandom(4)
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
        self.transport.write(bytes((0x80 | op, 0x80 | len(payload))) + mask + masked)

    def send_text(self, text):
        """Send one text message (a subscribe request; Binance needs none, the Coinbase recorder does)."""
        if self.transport is None or self.transport.is_closing():
            return
        payload = text.encode()
        n = len(payload)
        head = bytes((0x81, 0x80 | n)) if n < 126 else bytes((0x81, 0x80 | 126)) + n.to_bytes(2, "big")
        mask = os.urandom(4)
        self.transport.write(head + mask + bytes(b ^ mask[i & 3] for i, b in enumerate(payload)))

    def _closed_by_server(self, payload):
        code = int.from_bytes(payload[:2], "big") if len(payload) >= 2 else None
        reason = payload[2:].decode("utf-8", "replace")
        self._send(0x8, payload[:2])
        self._end(ConnectionError(f"closed by the server: code {code} {reason}".rstrip()))
        self.transport.close()

    # -- end

    def _end(self, exc, abort=False):
        self.on_message = _ignore
        if not self.opened.done():
            self.opened.set_result(exc)
        if not self.closed.done():
            self.closed.set_result(exc)
        if abort and self.transport is not None:
            self.transport.abort()

    def close(self):
        """Close from our side: a close frame (1000), then the transport. Nothing after it is read."""
        self._send(0x8, b"\x03\xe8")
        self._end(ConnectionError("closed by the recorder"))
        if self.transport is not None:
            self.transport.close()


def _ignore(raw):
    pass


def _deflate_params(header):
    """(window bits, kept decompressor or None) from the server's permessage-deflate answer."""
    offers = [o.strip() for o in header.split(",")]
    if len(offers) != 1:
        raise SocketError(f"extensions: {header[:200]}")
    name, *params = [x.strip() for x in offers[0].split(";")]
    if name != "permessage-deflate":
        raise SocketError(f"extension not asked for: {name[:200]}")
    seen, bits, keep = set(), 15, True
    for param in params:
        key, _, value = param.partition("=")
        key, value = key.strip(), value.strip().strip('"')
        if key in seen:
            raise SocketError(f"permessage-deflate: {key} twice")
        seen.add(key)
        if key == "server_no_context_takeover" and not value:
            keep = False
        elif key == "client_no_context_takeover" and not value:
            pass                                               # this client sends no messages
        elif key in ("server_max_window_bits", "client_max_window_bits") and value.isdigit() \
                and 8 <= int(value) <= 15:
            if key == "server_max_window_bits":
                bits = int(value)
        else:
            raise SocketError(f"permessage-deflate: {param[:200]}")
    return bits, zlib.decompressobj(-bits) if keep else None


async def open_socket(url):
    """Connect and do the opening handshake within OPEN_TIMEOUT_SECONDS; return the Socket."""
    u = urllib.parse.urlsplit(url)
    secure = u.scheme == "wss"
    port = u.port or (443 if secure else 80)
    host = u.hostname if u.port is None else f"{u.hostname}:{u.port}"
    path = (u.path or "/") + (f"?{u.query}" if u.query else "")
    context = (SSL_CONTEXT or ssl.create_default_context()) if secure else None
    loop = asyncio.get_running_loop()
    sock = None
    try:
        async with asyncio.timeout(OPEN_TIMEOUT_SECONDS):
            _, sock = await loop.create_connection(lambda: Socket(host, path), u.hostname, port, ssl=context)
            exc = await sock.opened
        if exc is not None:
            raise exc
    except BaseException:
        if sock is not None:
            sock._end(ConnectionError("the handshake failed"), abort=True)
        raise
    return sock


class Recorder:
    def __init__(self, root, min_free_gb, depth=False):
        self.depth = depth  # True: also the depth@100ms diffs and the REST depth snapshots
        self.run_id = str(int(time.time()))
        self.writer = Writer(root, self.run_id, min_free_gb)
        self.root = root
        self.counts = {}
        self.last_msg = {}
        self.depth_gaps = {}  # market -> symbols whose depth ids broke since their last snapshot
        self.gap_wake = {}  # market -> the Event its snapshot_loop waits on
        self.stop = asyncio.Event()

    def event(self, name, **fields):
        # The name is not called "kind": the seq_gap event has a "kind" field (before Oct 2026 that clash raised
        # TypeError, so every sequence gap ended the connection as a "disconnect").
        rec = {"event": name, "run": self.run_id, **fields}
        log.info("%s", rec)
        self.writer.write("meta_events", now_us(), json.dumps(rec, separators=(",", ":")).encode(), force=True)

    # ---- websocket side -------------------------------------------------

    async def run_market(self, market):
        cfg = MARKETS[market]
        kinds = ["trade", "depth@100ms", "bookTicker"] if self.depth else ["trade", "bookTicker"]
        streams = "/".join(f"{s.lower()}@{k}" for s in SYMBOLS for k in kinds)
        url = cfg["ws"] + streams
        backoff = 1
        disconnected_at = None
        while not self.stop.is_set():
            try:
                sock = await open_socket(url)
                try:
                    self.event("connect", market=market,
                               gap_since_us=disconnected_at)
                    backoff = 1
                    snap_task = asyncio.ensure_future(self.snapshot_loop(market)) if self.depth else None
                    try:
                        await self.read(market, sock)
                    finally:
                        if snap_task is not None:
                            snap_task.cancel()
                finally:
                    sock.close()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # network errors, server closes, DNS failures
                self.event("disconnect", market=market, error=repr(exc)[:300])
            disconnected_at = now_us()
            if self.stop.is_set():
                break
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 60)

    async def read(self, market, sock):
        """Handle the socket's messages until it closes (raised), the planned reconnect or STALL_SECONDS of silence."""
        loop = asyncio.get_running_loop()
        last_seq = {}  # (symbol, kind) -> last id seen on this connection
        last = loop.time()
        handle = self.handle
        done = loop.create_future()

        def on_message(raw):
            nonlocal last
            last = loop.time()
            handle(market, raw, last_seq)

        def finish(outcome):
            if not done.done():
                sock.on_message = _ignore
                done.set_result(outcome)

        # One timer for the stall, not one per message: when it rings it moves on to STALL_SECONDS after the last
        # message, or, when that time has come, ends the read. (5 ms early is the stall too: uvloop's timers can
        # ring up to 1 ms early.)
        def ring():
            nonlocal timer
            due = last + STALL_SECONDS
            if loop.time() < due - 0.005:
                timer = loop.call_at(due, ring)
            else:
                finish("stall")

        timer = loop.call_at(last + STALL_SECONDS, ring)
        planned = loop.call_at(last + RECONNECT_AFTER_SECONDS, finish, "planned_reconnect")
        pending, sock.pending = sock.pending, []
        sock.on_message = on_message
        sock.closed.add_done_callback(lambda f: finish(f.result()))
        try:
            for raw in pending:               # messages that came with the handshake answer
                on_message(raw)
            outcome = await done
        finally:
            timer.cancel()
            planned.cancel()
            sock.on_message = _ignore
        if outcome == "stall":
            self.event("stall", market=market, seconds=STALL_SECONDS)
        elif outcome == "planned_reconnect":
            self.event("planned_reconnect", market=market)
        else:
            raise outcome

    def handle(self, market, raw, last_seq):
        recv = now_us()
        if raw.__class__ is bytes and raw.isascii():
            b = _BOOK.match(raw)
            if b is not None and raw.find(b"}", b.end()) == len(raw) - 2 and raw[-1] == 0x7D:
                key = f"{market}_{b.group(4).decode()}_bookticker"
                self.writer.write(key, recv, raw[b.start(2):len(raw) - 1])
                self.counts[key] = self.counts.get(key, 0) + 1
                self.last_msg[market] = recv
                return
            m = _TRADE.match(raw) or _DEPTH.match(raw)
            if m is not None and self._handle_fast(market, raw, m, recv, last_seq):
                return
        self._handle_parsed(market, raw, recv, last_seq)

    def _handle_fast(self, market, raw, m, recv, last_seq):
        """`_handle_parsed` for a message the patterns read; False (nothing done) when it must be parsed."""
        end = len(raw) - 1
        # The first "}" after the ids must close "data" and the last byte close the envelope. Then, the message being
        # JSON, "data" holds no object and is the envelope's last key, so its text is raw[start of data:end].
        if raw.find(b"}", m.end()) != end - 1 or raw[end] != 0x7D:
            return False
        trade = m.group(1).endswith(b"@trade")
        if trade is not (m.re is _TRADE):
            return False                            # the parse reads the ids the stream name says
        sym = m.group(3).decode()
        if trade:
            kind, seq = "trade", int(m.group(4))
            link, step = seq, 1                     # trade ids go up by 1
        else:
            kind, seq = "depth", int(m.group(5))
            if market == "perp":
                if m.group(6) is None:
                    return False                    # no "pu" after "u": the parse finds it, or raises KeyError
                link, step = int(m.group(6)), 0     # pu is the previous u
            else:
                link, step = int(m.group(4)), 1     # U is the previous u + 1
        payload = raw[m.start(2):end]
        k = (sym, kind)
        prev = last_seq.get(k)
        if prev is not None and link != prev + step:
            data = json.loads(payload)
            self.event("seq_gap", market=market, symbol=sym, kind=kind, prev=prev,
                       got=data.get("t", data.get("U")), pu=data.get("pu"))
            if kind == "depth":
                self.depth_gap(market, sym)
        last_seq[k] = seq
        key = f"{market}_{sym}_{kind}"
        self.writer.write(key, recv, payload)
        self.counts[key] = self.counts.get(key, 0) + 1
        self.last_msg[market] = recv
        return True

    def _handle_parsed(self, market, raw, recv, last_seq):
        msg = json.loads(raw)
        stream, data = msg["stream"], msg["data"]
        sym = data["s"]
        if stream.endswith("@bookTicker"):
            key = f"{market}_{sym}_bookticker"
            self.writer.write(key, recv, json.dumps(data, separators=(",", ":")).encode())
            self.counts[key] = self.counts.get(key, 0) + 1
            self.last_msg[market] = recv
            return
        if stream.endswith("@trade"):
            kind = "trade"
            seq, first = data["t"], data["t"]
            prev_ok = lambda prev: first == prev + 1
        else:
            kind = "depth"
            seq = data["u"]
            if market == "perp":
                prev_ok = lambda prev: data["pu"] == prev
            else:
                prev_ok = lambda prev: data["U"] == prev + 1
        k = (sym, kind)
        prev = last_seq.get(k)
        if prev is not None and not prev_ok(prev):
            self.event("seq_gap", market=market, symbol=sym, kind=kind, prev=prev,
                       got=data.get("t", data.get("U")), pu=data.get("pu"))
            if kind == "depth":
                self.depth_gap(market, sym)
        last_seq[k] = seq
        key = f"{market}_{sym}_{kind}"
        self.writer.write(key, recv, json.dumps(data, separators=(",", ":")).encode())
        self.counts[key] = self.counts.get(key, 0) + 1
        self.last_msg[market] = recv

    # ---- snapshots --------------------------------------------------------

    def depth_gap(self, market, sym):
        """Ask for an early snapshot of sym: its book cannot be rebuilt past a break in the depth ids."""
        self.depth_gaps.setdefault(market, set()).add(sym)
        wake = self.gap_wake.get(market)
        if wake is not None:
            wake.set()

    async def snapshot_loop(self, market):
        """REST depth snapshots for one connection: every symbol SNAPSHOT_FIRST_SECONDS after the connect and then
        each SNAPSHOT_SECONDS, and a symbol GAP_SNAPSHOT_DELAY_SECONDS after a break in its depth ids (at most one
        such early round each GAP_SNAPSHOT_MIN_SECONDS), so its book can be rebuilt again from soon after the break."""
        loop = asyncio.get_running_loop()
        gaps = self.depth_gaps.setdefault(market, set())
        wake = self.gap_wake[market] = asyncio.Event()
        gaps.clear()                       # the first round takes every symbol
        await asyncio.sleep(SNAPSHOT_FIRST_SECONDS)
        full, next_early = True, 0.0
        while True:
            syms = SYMBOLS if full else [s for s in SYMBOLS if s in gaps]
            gaps.clear()                   # a break from now on asks for a new snapshot
            wake.clear()
            if not full:
                next_early = loop.time() + GAP_SNAPSHOT_MIN_SECONDS
            for sym in syms:
                url = MARKETS[market]["rest"].format(sym=sym)
                sent = now_us()
                try:
                    body = await loop.run_in_executor(None, fetch, url)
                    recv = now_us()
                    payload = b'{"sent":%d,"book":%s}' % (sent, body)
                    self.writer.write(f"{market}_{sym}_snapshot", recv, payload)
                except Exception as exc:
                    self.event("snapshot_error", market=market, symbol=sym, error=repr(exc)[:300])
                await asyncio.sleep(SNAPSHOT_SPACING_SECONDS)
            if full:
                next_full = loop.time() + SNAPSHOT_SECONDS
            # Sleep to the next full round, or until a depth break asks for an early one. A full round due first
            # takes the early one's place.
            try:
                await asyncio.wait_for(wake.wait(), max(0.0, next_full - loop.time()))
            except asyncio.TimeoutError:
                full = True
                continue
            delay = max(GAP_SNAPSHOT_DELAY_SECONDS, next_early - loop.time())
            to_full = next_full - loop.time()
            full = delay >= to_full
            await asyncio.sleep(max(0.0, min(delay, to_full)))

    # ---- housekeeping -----------------------------------------------------

    async def housekeeping(self):
        last_beat = 0
        while not self.stop.is_set():
            await asyncio.sleep(FLUSH_SECONDS)
            self.writer.rotate_idle()
            self.writer.flush()
            free = self.writer.free_bytes()
            if not self.writer.paused and free < self.writer.min_free:
                self.writer.paused = True
                self.event("disk_pause", free_gb=round(free / 1e9, 2))
            elif self.writer.paused and free > self.writer.min_free + 1e9:
                self.writer.paused = False
                self.event("disk_resume", free_gb=round(free / 1e9, 2))
            if time.time() - last_beat >= HEARTBEAT_SECONDS:
                last_beat = time.time()
                self.event("heartbeat", counts=self.counts, free_gb=round(free / 1e9, 2),
                           paused=self.writer.paused)
                self.write_status(free)
                self.counts = {}

    def write_status(self, free):
        status = {
            "run": self.run_id,
            "updated_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "last_message_age_s": {m: round(time.time() - t / 1e6, 1) for m, t in self.last_msg.items()},
            "free_gb": round(free / 1e9, 2),
            "paused_for_disk": self.writer.paused,
            "last_minute_counts": self.counts,
        }
        tmp = os.path.join(self.root, "status.json.tmp")
        with open(tmp, "w") as f:
            json.dump(status, f, indent=1)
        os.replace(tmp, os.path.join(self.root, "status.json"))

    async def main(self):
        loop = asyncio.get_event_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, self.stop.set)
        leftovers = finalize_leftovers(self.root)
        self.event("start", symbols=SYMBOLS, markets=list(MARKETS), depth=self.depth, finalized_leftover_parts=leftovers,
                   loop=type(loop).__module__.split(".")[0])
        tasks = [asyncio.ensure_future(self.run_market(m)) for m in MARKETS]
        tasks.append(asyncio.ensure_future(self.housekeeping()))
        await self.stop.wait()
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.event("stop")
        self.writer.close_all()


def fetch(url):
    req = urllib.request.Request(url, headers={"User-Agent": "binance-recorder"})
    with urllib.request.urlopen(req, timeout=15) as r:
        return r.read()


def parse_args():
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--root", default=os.path.expanduser("~/binance-data"))
    p.add_argument("--min-free-gb", type=float, default=3.0,
                   help="pause writing (and log it) when free disk drops below this")
    p.add_argument("--depth", action="store_true",
                   help="also record depth@100ms diffs and REST depth snapshots (off by default from 2026-11-18)")
    return p.parse_args()


if __name__ == "__main__":
    if sys.version_info < (3, 11):
        sys.exit("recorder.py needs Python 3.11 or newer")
    args = parse_args()
    os.makedirs(args.root, exist_ok=True)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    try:
        import uvloop
    except ImportError:
        uvloop = None
    (uvloop.run if uvloop is not None else asyncio.run)(Recorder(args.root, args.min_free_gb, depth=args.depth).main())
