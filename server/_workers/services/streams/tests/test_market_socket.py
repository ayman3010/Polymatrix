"""MarketSocket against real servers on localhost: messages, keepalive, closing, TLS, and the stream service on it."""

import asyncio
import base64
import datetime
import hashlib
import json
import os
import ssl
import sys
import tempfile

import pytest
import websockets

SERVER_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), *[".."] * 4))
if SERVER_DIR not in sys.path:
    sys.path.insert(0, SERVER_DIR)

from _workers.services.streams.market_socket import MarketSocket, MarketSocketRejected  # noqa: E402
from _workers.services.streams.polymarket_data_stream_service import PolymarketDataStreamService  # noqa: E402


async def _serve(handler, **kwargs):
    server = await websockets.serve(handler, "127.0.0.1", 0, compression=None, ping_interval=None, **kwargs)
    return server, server.sockets[0].getsockname()[1]


async def _raw_server(response: bytes):
    """A TCP server that answers the opening request with `response` (101 with the right accept when it has
    `{accept}`), then stays silent: it never answers a ping."""

    async def handle(reader, writer):
        head = await reader.readuntil(b"\r\n\r\n")
        key = [line.split(b":", 1)[1].strip() for line in head.split(b"\r\n") if line.lower().startswith(b"sec-websocket-key")][0]
        accept = base64.b64encode(hashlib.sha1(key + b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11").digest())
        writer.write(response.replace(b"{accept}", accept))
        await writer.drain()
        try:
            await reader.read()
        finally:
            writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    return server, server.sockets[0].getsockname()[1]


def test_messages_arrive_in_order_with_fragments_binary_and_server_pings():
    async def run():
        got = []

        async def handler(ws):
            async for m in ws:
                await ws.send(m)
                await ws.send(m * 1000)
                await ws.send(["frag1-", "frag2-", "frag3"])
                await ws.send(b"\x00\x01binary")
                await ws.ping(b"srv")
                await ws.send("x" * 70000)

        server, port = await _serve(handler)
        sock = await MarketSocket.open(f"ws://127.0.0.1:{port}/ws/market?x=1", got.extend, ping_interval=0.05, ping_timeout=1)
        await sock.send("hello")
        await asyncio.sleep(0.4)  # several keepalive pings, all answered
        assert sock.is_open
        await sock.close()
        server.close()
        return got, sock

    got, sock = asyncio.run(run())
    assert got == ["hello", "hello" * 1000, "frag1-frag2-frag3", b"\x00\x01binary", "x" * 70000]
    assert sock.close_code == 1000


def test_server_close_code_and_reason_are_kept():
    async def run():
        async def handler(ws):
            await ws.close(1013, "slow consumer: send buffer full")

        server, port = await _serve(handler)
        sock = await MarketSocket.open(f"ws://127.0.0.1:{port}/", lambda ms: None)
        await asyncio.wait_for(sock.wait_closed(), 3)
        server.close()
        return sock

    sock = asyncio.run(run())
    assert (sock.close_code, sock.close_reason) == (1013, "slow consumer: send buffer full")


def test_unanswered_ping_ends_the_connection():
    async def run():
        server, port = await _raw_server(
            b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
            b"Sec-WebSocket-Accept: {accept}\r\n\r\n"
        )
        sock = await MarketSocket.open(f"ws://127.0.0.1:{port}/", lambda ms: None, ping_interval=0.05, ping_timeout=0.1)
        await asyncio.wait_for(sock.wait_closed(), 3)
        server.close()
        return sock

    sock = asyncio.run(run())
    assert (sock.close_code, sock.close_reason) == (1011, "keepalive ping timeout")


def test_a_refused_upgrade_raises_rejected():
    async def run():
        server, port = await _raw_server(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
        try:
            with pytest.raises(MarketSocketRejected, match="403"):
                await MarketSocket.open(f"ws://127.0.0.1:{port}/", lambda ms: None)
        finally:
            server.close()

    asyncio.run(run())


def test_coalescing_reads_a_burst_in_fewer_reads():
    async def run(coalesce_s):
        got = []

        async def handler(ws):
            await ws.recv()
            for i in range(20):
                await ws.send(f"m{i}")
                await asyncio.sleep(0.005)
            await asyncio.sleep(0.2)

        server, port = await _serve(handler)
        sock = await MarketSocket.open(f"ws://127.0.0.1:{port}/", got.extend, coalesce_s=coalesce_s)
        await sock.send("go")
        await asyncio.sleep(0.4)
        await sock.close()
        server.close()
        return got, sock.reads

    plain_msgs, plain_reads = asyncio.run(run(0.0))
    coal_msgs, coal_reads = asyncio.run(run(0.03))
    assert plain_msgs == coal_msgs == [f"m{i}" for i in range(20)]
    assert plain_reads >= 15 and coal_reads <= 6


def _self_signed(tmp):
    crypto = pytest.importorskip("cryptography")  # noqa: F841
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
        .serial_number(x509.random_serial_number()).not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False)
        .sign(key, hashes.SHA256())
    )
    cert_path, key_path = os.path.join(tmp, "cert.pem"), os.path.join(tmp, "key.pem")
    with open(cert_path, "wb") as f:
        f.write(cert.public_bytes(serialization.Encoding.PEM))
    with open(key_path, "wb") as f:
        f.write(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    return cert_path, key_path


def test_wss_with_certificate_check():
    with tempfile.TemporaryDirectory() as tmp:
        cert_path, key_path = _self_signed(tmp)
        server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server_ctx.load_cert_chain(cert_path, key_path)
        client_ctx = ssl.create_default_context(cafile=cert_path)

        async def run():
            got = []

            async def handler(ws):
                async for m in ws:
                    for i in range(50):
                        await ws.send(f"{m}{i}")

            server = await websockets.serve(handler, "localhost", 0, ssl=server_ctx, compression=None)
            port = server.sockets[0].getsockname()[1]
            sock = await MarketSocket.open(f"wss://localhost:{port}/ws", got.extend, ssl_context=client_ctx)
            await sock.send("t")
            await asyncio.sleep(0.3)
            await sock.close()
            with pytest.raises(ssl.SSLCertVerificationError):
                await MarketSocket.open(f"wss://localhost:{port}/ws", lambda ms: None)  # default trust store
            server.close()
            return got

        assert asyncio.run(run()) == [f"t{i}" for i in range(50)]


def _book(asset):
    return {"event_type": "book", "asset_id": asset, "market": "cond", "bids": [{"price": "0.48", "size": "10"}],
            "asks": [{"price": "0.52", "size": "20"}]}


def test_stream_service_reads_books_and_reconnects_after_a_server_close(monkeypatch):
    monkeypatch.delenv("PM_MARKET_SOCKET", raising=False)

    async def run():
        connections = []

        async def handler(ws):
            connections.append(ws)
            sub = json.loads(await ws.recv())
            await ws.send(json.dumps([_book(a) for a in sub["assets_ids"]]))
            await ws.send(json.dumps({"market": "cond", "event_type": "price_change", "timestamp": "1", "price_changes": [
                {"asset_id": "up", "price": "0.5", "size": "7", "side": "BUY", "hash": "h", "best_bid": "0.5", "best_ask": "0.52"}]}))
            await ws.send(json.dumps({"market": "cond", "asset_id": "up", "event_type": "best_bid_ask",
                                      "best_bid": "0.5", "best_ask": "0.52", "spread": "0.02", "timestamp": "2"}))
            if len(connections) == 1:
                await asyncio.sleep(0.05)
                await ws.close(1013, "slow consumer: send buffer full")
                return
            await asyncio.sleep(5)

        server, port = await _serve(handler)
        monkeypatch.setattr(PolymarketDataStreamService, "WS_URL", f"ws://127.0.0.1:{port}/ws/market")
        monkeypatch.setattr(PolymarketDataStreamService, "RECONNECT_DELAY_INITIAL", 0.05)
        service = PolymarketDataStreamService()
        updates = []

        async def on_price(condition_id, price_data):
            updates.append((condition_id, price_data["best_bid"], price_data["best_ask"]))

        service.set_price_update_callback(on_price)
        await service.subscribe(["up"])
        await service.start()
        assert isinstance(service.websocket, MarketSocket)
        for _ in range(100):
            if len(connections) >= 2 and len(updates) >= 2:
                break
            await asyncio.sleep(0.02)
        books = service.order_books.levels("up", "SELL"), service.order_books.top("up")
        await service.stop()
        server.close()
        return connections, updates, books

    connections, updates, (bids, top) = asyncio.run(run())
    assert len(connections) == 2  # reconnected after the 1013 close, without the old 5 s wait
    assert updates == [("cond", 0.5, 0.52), ("cond", 0.5, 0.52)]
    assert bids == [(0.5, 7.0), (0.48, 10.0)] and top == (0.5, 0.52)


def test_websockets_library_is_kept_behind_a_proxy_or_on_request(monkeypatch):
    for name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy",
                 "NO_PROXY", "no_proxy", "PM_MARKET_SOCKET"):
        monkeypatch.delenv(name, raising=False)
    assert PolymarketDataStreamService()._use_market_socket()
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:3128")
    assert not PolymarketDataStreamService()._use_market_socket()
    monkeypatch.setenv("NO_PROXY", "ws-subscriptions-clob.polymarket.com")
    assert PolymarketDataStreamService()._use_market_socket()
    monkeypatch.delenv("HTTPS_PROXY")
    monkeypatch.setenv("PM_MARKET_SOCKET", "websockets")
    assert not PolymarketDataStreamService()._use_market_socket()
