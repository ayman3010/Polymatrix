"""MarketSocket reads into one preallocated buffer and stops TLS reads when nothing is pending: the same bytes,
at the same reads, as the old recv() and read-until-SSLWantReadError code."""

import os
import random
import socket
import ssl
import sys

import pytest

SERVER_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), *[".."] * 4))
if SERVER_DIR not in sys.path:
    sys.path.insert(0, SERVER_DIR)

from _workers.services.streams import market_socket  # noqa: E402
from _workers.services.streams.market_socket import MarketSocket  # noqa: E402
from _workers.services.streams.tests.test_market_socket import _self_signed  # noqa: E402


class _OldSocket(MarketSocket):
    """`_read` and `_tls_read` as they were: recv() of a new bytes object, TLS reads until SSLWantReadError."""

    def _read(self):
        received = False
        try:
            while True:
                try:
                    data = self._sock.recv(market_socket._READ_SIZE)
                except (BlockingIOError, InterruptedError):
                    break
                if not data:
                    if received:
                        self._take_received()
                    self._lost(None)
                    return
                received = True
                if self._tls is not None:
                    self._tls_in.write(data)
                else:
                    self._buf += data
                if len(data) < market_socket._READ_SIZE:
                    break
            if received:
                self._take_received()
        except Exception as exc:
            self._fail(exc)

    def _tls_read(self):
        chunks = []
        while True:
            try:
                chunk = self._tls.read(market_socket._READ_SIZE)
            except ssl.SSLWantReadError:
                break
            except ssl.SSLZeroReturnError:
                break
            if not chunk:
                break
            chunks.append(chunk)
        self._buf += b"".join(chunks)


def _frame(payload, opcode=0x1):
    n = len(payload)
    if n < 126:
        head = bytes((0x80 | opcode, n))
    elif n < 65536:
        head = bytes((0x80 | opcode, 126)) + n.to_bytes(2, "big")
    else:
        head = bytes((0x80 | opcode, 127)) + n.to_bytes(8, "big")
    return head + payload


def _stream(rng, count):
    """Server frames: mostly small text, some large, a few binary and pings; with the messages and pings."""
    data, messages, pings = bytearray(), [], []
    for i in range(count):
        roll = rng.random()
        if roll < 0.03:
            data += _frame(b"p%d" % i, 0x9)
            pings.append(b"p%d" % i)
            continue
        if roll < 0.06:
            payload = os.urandom(rng.randrange(0, 300))
            data += _frame(payload, 0x2)
            messages.append(payload)
            continue
        size = rng.randrange(20, 70000) if roll < 0.1 else rng.randrange(0, 900)
        text = ("é" if rng.random() < 0.1 else "") + "".join(rng.choice("abc{}\":,0123456789") for _ in range(size))
        data += _frame(text.encode())
        messages.append(text)
    return bytes(data), messages, pings


def _client_frames(data):
    """(opcode, unmasked payload) of the client's short frames."""
    out, i = [], 0
    while i < len(data):
        opcode, n, key = data[i] & 0x0F, data[i + 1] & 0x7F, data[i + 2:i + 6]
        out.append((opcode, bytes(x ^ key[j % 4] for j, x in enumerate(data[i + 6:i + 6 + n]))))
        i += 6 + n
    return out


def _chunks(rng, data):
    i = 0
    while i < len(data):
        n = rng.choice([rng.randrange(1, 8), rng.randrange(1, 700), rng.randrange(1, 9000), rng.randrange(1, 60000)])
        yield data[i:i + n]
        i += n


def _tls_chunks(rng, data):
    """Ciphertext cut anywhere, or (as reads mostly come) after 1 to 4 whole records or inside one."""
    if rng.random() < 0.3:
        yield from _chunks(rng, data)
        return
    records, i = [], 0
    while i < len(data):
        n = 5 + int.from_bytes(data[i + 3:i + 5], "big")
        records.append(data[i:i + n])
        i += n
    i = 0
    while i < len(records):
        if rng.random() < 0.5:
            k = rng.randrange(1, 5)
            yield b"".join(records[i:i + k])
            i += k
        else:
            yield from _chunks(rng, records[i])
            i += 1


def _open_pair(cls):
    """An open socket on one end of a socket pair; the test writes to the other end."""
    got = []
    reads = []
    sock = cls("ws://127.0.0.1/ws", lambda ms: (got.extend(ms), reads.append(len(ms))))
    a, b = socket.socketpair()
    for end in (a, b):
        end.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 1 << 20)
        end.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1 << 20)
    a.setblocking(False)
    sock._sock, sock._fd, sock._state = a, a.fileno(), "open"
    return sock, b, got, reads


@pytest.mark.parametrize("read_size", [262144, 4096, 64, 7])
def test_plain_reads_match_the_old_code(monkeypatch, read_size):
    """The same chunks through both versions: the same messages at the same reads, then the same end."""
    monkeypatch.setattr(market_socket, "_READ_SIZE", read_size)
    rng = random.Random(read_size)
    data, messages, pings = _stream(rng, 400)
    old, old_peer, old_got, old_reads = _open_pair(_OldSocket)
    new, new_peer, new_got, new_reads = _open_pair(MarketSocket)
    assert len(new._rbuf) == read_size
    unread = 0
    for chunk in _chunks(rng, data):
        old_peer.sendall(chunk)
        new_peer.sendall(chunk)
        unread += len(chunk)
        if unread > 50000 or rng.random() < 0.7:   # keep well inside the socket buffers
            old._read()
            new._read()
            unread = 0
            assert new_reads == old_reads and new_got == old_got and new._buf == old._buf
    old._read()
    new._read()
    pongs = [_client_frames(peer.recv(1 << 20, socket.MSG_DONTWAIT)) for peer in (old_peer, new_peer)]
    assert pongs[1] == pongs[0] == [(0xA, p) for p in pings]
    for peer in (old_peer, new_peer):
        peer.close()
    for _ in range(2):   # the read that finds the end of the stream
        old._read()
        new._read()
        assert new_got == old_got and new_reads == old_reads and new.is_open == old.is_open
    assert new_got == messages and not new.is_open
    assert (new.close_code, new.reads, new.messages) == (old.close_code, old.reads, old.messages) == (1006, len(old_reads), len(messages))


@pytest.fixture(scope="module")
def tls_files(tmp_path_factory):
    return _self_signed(str(tmp_path_factory.mktemp("tls")))


def _contexts(tls_files, version):
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server.load_cert_chain(*tls_files)
    server.minimum_version = server.maximum_version = version
    client = ssl.create_default_context(cafile=tls_files[0])
    return server, client


def _handshake(client, client_in, client_out, server, server_in, server_out):
    done = set()
    while len(done) < 2:
        for name, obj in (("client", client), ("server", server)):
            if name not in done:
                try:
                    obj.do_handshake()
                    done.add(name)
                except ssl.SSLWantReadError:
                    pass
        server_in.write(client_out.read())
        if len(done) < 2:
            client_in.write(server_out.read())


def _nothing_left(tls):
    """A further read gives no plaintext (what the old loop's last read found)."""
    try:
        return tls.read(65536) == b""
    except (ssl.SSLWantReadError, ssl.SSLZeroReturnError):
        return True


@pytest.mark.parametrize("version", [ssl.TLSVersion.TLSv1_2, ssl.TLSVersion.TLSv1_3])
@pytest.mark.parametrize("read_size", [262144, 1000, 7])
def test_tls_read_leaves_no_plaintext_behind(tls_files, monkeypatch, version, read_size):
    """Records of 1 B to 40 KB (session tickets and close_notify too), the ciphertext cut anywhere: after each
    _tls_read nothing more can be read, and the plaintext is all there, in order."""
    monkeypatch.setattr(market_socket, "_READ_SIZE", read_size)
    rng = random.Random(read_size * 10 + version)
    server_ctx, client_ctx = _contexts(tls_files, version)
    reads = 0
    for _ in range(12):
        sock = MarketSocket("wss://localhost/ws", lambda ms: None, ssl_context=client_ctx)
        sock._tls_in, sock._tls_out = ssl.MemoryBIO(), ssl.MemoryBIO()
        sock._tls = client_ctx.wrap_bio(sock._tls_in, sock._tls_out, server_hostname="localhost")
        server_in, server_out = ssl.MemoryBIO(), ssl.MemoryBIO()
        server = server_ctx.wrap_bio(server_in, server_out, server_side=True)
        _handshake(sock._tls, sock._tls_in, sock._tls_out, server, server_in, server_out)
        sent = bytearray()
        for _ in range(rng.randrange(1, 40)):
            payload = os.urandom(rng.choice([rng.randrange(1, 60), rng.randrange(1, 2000), rng.randrange(1, 40000)]))
            server.write(payload)
            sent += payload
        if rng.random() < 0.5:
            try:
                server.unwrap()
            except ssl.SSLWantReadError:
                pass
        for chunk in _tls_chunks(rng, server_out.read()):
            sock._tls_in.write(chunk)
            sock._tls_read()
            reads += 1
            assert _nothing_left(sock._tls)
        assert sock._buf == sent
    assert reads > 100


@pytest.mark.parametrize("read_size", [262144, 512])
def test_wss_reads_deliver_every_frame_at_once(tls_files, monkeypatch, read_size):
    """The whole read path over a socket: frames come out at the read that completes them, pings are answered."""
    monkeypatch.setattr(market_socket, "_READ_SIZE", read_size)
    rng = random.Random(read_size)
    server_ctx, client_ctx = _contexts(tls_files, ssl.TLSVersion.TLSv1_3)
    sock, peer, got, reads = _open_pair(MarketSocket)
    sock._tls_in, sock._tls_out = ssl.MemoryBIO(), ssl.MemoryBIO()
    sock._tls = client_ctx.wrap_bio(sock._tls_in, sock._tls_out, server_hostname="localhost")
    server_in, server_out = ssl.MemoryBIO(), ssl.MemoryBIO()
    server = server_ctx.wrap_bio(server_in, server_out, server_side=True)
    _handshake(sock._tls, sock._tls_in, sock._tls_out, server, server_in, server_out)
    data, messages, pings = _stream(rng, 300)
    server.write(data)
    for chunk in _tls_chunks(rng, server_out.read()):
        peer.sendall(chunk)
        sock._read()
        assert _nothing_left(sock._tls)
        try:
            server_in.write(peer.recv(1 << 20, socket.MSG_DONTWAIT))
        except BlockingIOError:
            pass
    assert got == messages and sock.is_open and reads
    pongs = bytearray()
    while True:
        try:
            pongs += server.read(65536)
        except ssl.SSLWantReadError:
            break
    assert pings and _client_frames(pongs) == [(0xA, p) for p in pings]
