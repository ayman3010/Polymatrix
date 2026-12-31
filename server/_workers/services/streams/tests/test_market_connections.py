"""The stream service spreads its assets over a few market connections and opens a new one at once after a close."""

import asyncio
import json
import os
import socket
import sys
import time

import websockets

SERVER_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), *[".."] * 4))
if SERVER_DIR not in sys.path:
    sys.path.insert(0, SERVER_DIR)

from _workers.services.streams import market_socket  # noqa: E402
from _workers.services.streams.market_socket import MarketSocket, MarketSocketRejected  # noqa: E402
from _workers.services.streams.polymarket_data_stream_service import PolymarketDataStreamService  # noqa: E402


class FakeChannel:
    """A market channel on localhost: it keeps each connection's subscribed assets, answers a subscription with a
    book per asset, and can close a connection on request."""

    def __init__(self):
        self.connections = []         # [{"ws", "assets", "opened", "closed"}]
        self.server = None
        self.port = None
        self.refuse_with = None       # an HTTP status (429, 403) to refuse the upgrades with
        self.refused = 0

    async def start(self):
        async def process_request(connection, request):
            if self.refuse_with is not None:
                self.refused += 1
                return connection.respond(self.refuse_with, "busy\n")
            return None

        self.server = await websockets.serve(self.handler, "127.0.0.1", 0, compression=None, ping_interval=None,
                                             process_request=process_request)
        self.port = self.server.sockets[0].getsockname()[1]
        return f"ws://127.0.0.1:{self.port}/ws/market"

    async def handler(self, ws):
        conn = {"ws": ws, "assets": [], "opened": time.monotonic(), "closed": None}
        self.connections.append(conn)
        try:
            async for raw in ws:
                if raw == "PING":
                    conn.setdefault("pings", []).append(time.monotonic())
                    continue
                msg = json.loads(raw)
                ids = msg["assets_ids"]
                if msg["operation"] == "subscribe":
                    conn["assets"] += [a for a in ids if a not in conn["assets"]]
                    await ws.send(json.dumps([_book(a) for a in ids]))
                else:
                    conn["assets"] = [a for a in conn["assets"] if a not in ids]
        except websockets.ConnectionClosed:
            pass
        finally:
            conn["closed"] = time.monotonic()

    def open_with(self, asset):
        return [c for c in self.connections if c["closed"] is None and asset in c["assets"]]

    async def close(self, conn, code=1013, reason="slow consumer: send buffer full"):
        await conn["ws"].close(code, reason)

    async def send(self, conn, event):
        await conn["ws"].send(event if isinstance(event, str) else json.dumps(event, separators=(",", ":")))

    def stop(self):
        self.server.close()


def _book(asset):
    return {"event_type": "book", "asset_id": asset, "market": f"m-{asset}",
            "bids": [{"price": "0.48", "size": "10"}], "asks": [{"price": "0.52", "size": "20"}]}


def _price_change(*entries):
    """One price_change event; its entries (asset, price, size, side) are in the key order of the live channel."""
    return {"market": "m", "price_changes": [{"asset_id": a, "price": p, "size": z, "side": s, "hash": "h"}
                                             for a, p, z, s in entries],
            "timestamp": "1", "event_type": "price_change"}


async def _until(check, timeout=3.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if check():
            return True
        await asyncio.sleep(0.01)
    return False


def _service(monkeypatch, url, connections=4, **attrs):
    monkeypatch.delenv("PM_MARKET_SOCKET", raising=False)
    monkeypatch.setenv("PM_MARKET_CONNECTIONS", str(connections))
    monkeypatch.setattr(PolymarketDataStreamService, "WS_URL", url)
    for name, value in attrs.items():
        monkeypatch.setattr(PolymarketDataStreamService, name, value)
    return PolymarketDataStreamService()


def test_assets_are_spread_over_the_connections_and_a_pair_shares_one(monkeypatch):
    async def run():
        channel = FakeChannel()
        url = await channel.start()
        service = _service(monkeypatch, url, connections=3)
        service.order_books.link_pair("up1", "down1")
        await service.subscribe(["a", "b", "up1"])
        await service.start()
        await service.subscribe(["c", "down1"])
        assert await _until(lambda: sum(len(c["assets"]) for c in channel.connections) == 5)
        per_connection = sorted(sorted(c["assets"]) for c in channel.connections)
        books = {a: service.order_books.top(a) for a in ("a", "b", "c", "up1", "down1")}
        await service.stop()
        channel.stop()
        return per_connection, books

    per_connection, books = asyncio.run(run())
    # a, b and up1 go one per connection; c goes to the first of the least loaded; down1 joins its pair's connection
    assert per_connection == [["a", "c"], ["b"], ["down1", "up1"]]
    assert all(top == (0.48, 0.52) for top in books.values())


def test_one_connection_is_the_old_behaviour(monkeypatch):
    async def run():
        channel = FakeChannel()
        url = await channel.start()
        service = _service(monkeypatch, url, connections=1)
        await service.subscribe(["a", "b", "c"])
        await service.start()
        assert await _until(lambda: channel.connections and len(channel.connections[0]["assets"]) == 3)
        count = len(channel.connections)
        await service.stop()
        channel.stop()
        return count

    assert asyncio.run(run()) == 1


def test_a_close_reopens_only_that_connection_and_at_once_after_a_healthy_one(monkeypatch):
    async def run():
        channel = FakeChannel()
        url = await channel.start()
        service = _service(monkeypatch, url, connections=2, HEALTHY_CONNECTION_SECONDS=0.2)
        await service.subscribe(["a", "b"])
        await service.start()
        assert await _until(lambda: channel.open_with("a") and channel.open_with("b"))
        await asyncio.sleep(0.3)                       # both are healthy now
        first_a = channel.open_with("a")[0]
        first_b = channel.open_with("b")[0]
        await channel.close(first_a)
        closed = time.monotonic()
        assert await _until(lambda: channel.open_with("a"))
        gap = channel.open_with("a")[0]["opened"] - closed
        b_untouched = channel.open_with("b") == [first_b]
        await service.stop()
        channel.stop()
        return gap, b_untouched, len(channel.connections)

    gap, b_untouched, total = asyncio.run(run())
    assert gap < 0.5          # the old service waited 1 s
    assert b_untouched and total == 3


def test_a_connection_that_ends_at_once_waits_longer_each_time(monkeypatch):
    async def run():
        channel = FakeChannel()
        url = await channel.start()
        service = _service(monkeypatch, url, connections=1, HEALTHY_CONNECTION_SECONDS=5,
                           RECONNECT_DELAY_SHORT=0.1, RECONNECT_DELAY_SHORT_MAX=0.4)
        await service.subscribe(["a"])
        await service.start()
        gaps = []
        for _ in range(4):
            assert await _until(lambda: channel.open_with("a"))
            conn = channel.open_with("a")[0]
            await channel.close(conn)
            closed = time.monotonic()
            assert await _until(lambda: channel.open_with("a"))
            gaps.append(channel.open_with("a")[0]["opened"] - closed)
        await service.stop()
        channel.stop()
        return gaps

    gaps = asyncio.run(run())
    # 0.1, then doubled up to the 0.4 s cap; the upper margin is for a slow test machine
    assert all(want - 0.01 <= gap < want + 0.09 for gap, want in zip(gaps, [0.1, 0.2, 0.4, 0.4])), gaps


def test_an_emptied_connection_stays_closed_until_it_gets_an_asset(monkeypatch):
    async def run():
        channel = FakeChannel()
        url = await channel.start()
        service = _service(monkeypatch, url, connections=2, HEALTHY_CONNECTION_SECONDS=0.05)
        await service.subscribe(["a", "b"])
        await service.start()
        assert await _until(lambda: channel.open_with("a") and channel.open_with("b"))
        conn_b = channel.open_with("b")[0]
        await service.unsubscribe(["b"])
        assert await _until(lambda: conn_b["assets"] == [])
        await channel.close(conn_b, 1008, "no subscription")
        await asyncio.sleep(0.3)
        count_idle = len(channel.connections)          # no new connection for an empty set
        await service.subscribe(["c"])                  # the emptiest connection takes it and opens
        assert await _until(lambda: channel.open_with("c"))
        state = (sorted(service.get_subscribed_assets()), len(channel.connections), service.order_books.top("b"))
        await service.stop()
        channel.stop()
        return count_idle, state

    count_idle, (subscribed, total, book_b) = asyncio.run(run())
    assert count_idle == 2
    assert subscribed == ["a", "c"] and total == 3 and book_b == (None, None)


def test_a_busy_server_is_tried_again_with_the_same_client(monkeypatch):
    async def run():
        channel = FakeChannel()
        url = await channel.start()
        service = _service(monkeypatch, url, connections=1, RECONNECT_DELAY_INITIAL=0.05)
        channel.refuse_with = 429
        await service.subscribe(["a"])
        await service.start()
        assert await _until(lambda: channel.refused >= 2)
        channel.refuse_with = None
        assert await _until(lambda: channel.open_with("a"))
        lean = service._lean_socket and isinstance(service.websocket, MarketSocket)
        await service.stop()
        channel.stop()
        return lean

    assert asyncio.run(run())


def test_a_refused_upgrade_still_falls_back_to_the_websockets_library(monkeypatch):
    async def run():
        channel = FakeChannel()
        url = await channel.start()
        service = _service(monkeypatch, url, connections=1)
        channel.refuse_with = 403
        await service.subscribe(["a"])
        task = asyncio.create_task(service.start())
        await asyncio.sleep(0.1)
        channel.refuse_with = None
        await task
        assert await _until(lambda: channel.open_with("a"))
        state = service._lean_socket, type(service.websocket).__name__
        await service.stop()
        channel.stop()
        return state

    lean, kind = asyncio.run(run())
    assert lean is False and kind != "MarketSocket"


def test_rejected_upgrades_say_when_the_server_is_busy():
    assert MarketSocketRejected("x", status=429).busy
    assert MarketSocketRejected("x", status=503).busy
    assert not MarketSocketRejected("x", status=403).busy
    assert not MarketSocketRejected("x").busy


def test_connections_share_one_tls_context_and_reuse_the_address(monkeypatch):
    async def run():
        channel = FakeChannel()
        url = await channel.start()
        loop = asyncio.get_running_loop()
        lookups = []
        real = loop.getaddrinfo

        async def counting(*args, **kwargs):
            lookups.append(args[:2])
            await asyncio.sleep(0.05)
            if args[0] == "hang.invalid":
                await asyncio.sleep(0.3)                # the resolver does not answer in time
                raise socket.gaierror("no answer")
            return await real(*args, **kwargs)

        monkeypatch.setattr(loop, "getaddrinfo", counting)
        market_socket._addresses.clear()
        first, second = await asyncio.gather(MarketSocket.open(url, lambda ms: None),
                                             MarketSocket.open(url, lambda ms: None))   # share one lookup
        third = await MarketSocket.open(url, lambda ms: None)                          # from the cache
        for sock in (first, second, third):
            await sock.close()
        after_two = len(lookups)
        # A failed connect forgets the address, so the next open looks it up again.
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        dead_port = listener.getsockname()[1]
        listener.close()
        dead = f"ws://127.0.0.1:{dead_port}/"
        for _ in range(2):
            try:
                await MarketSocket.open(dead, lambda ms: None)
            except OSError:
                pass
        # Attempts while a lookup hangs wait for that lookup; they do not start more of them.
        for _ in range(2):
            try:
                await MarketSocket.open("ws://hang.invalid:1/", lambda ms: None, open_timeout=0.1)
            except asyncio.TimeoutError:
                pass
        await asyncio.sleep(0.4)
        channel.stop()
        return after_two, len(lookups), dict(market_socket._lookups)

    after_two, total, in_flight = asyncio.run(run())
    assert after_two == 1 and total == 4 and in_flight == {}
    a = MarketSocket("wss://example.invalid/ws", lambda ms: None)
    b = MarketSocket("wss://example.invalid/ws", lambda ms: None)
    assert a._ssl_context is b._ssl_context and a._ssl_context.check_hostname


def test_old_data_of_an_asset_that_moved_to_another_connection_is_not_used(monkeypatch):
    """The monitor switches a market from token u to token d; d lands on another connection, and the old
    connection still delivers data sent before the switch. None of it may reach d's book, trades or prices."""
    async def run():
        channel = FakeChannel()
        url = await channel.start()
        service = _service(monkeypatch, url, connections=3)
        trades, prices = [], []
        service.set_trade_callback(trades.append)

        async def on_price(condition_id, data):
            prices.append(data)

        service.set_price_update_callback(on_price)
        await service.subscribe(["x", "u", "y"])
        await service.start()
        assert await _until(lambda: all(channel.open_with(a) for a in ("x", "u", "y")))
        old = channel.open_with("u")[0]
        await service.unsubscribe(["x"])
        await service.unsubscribe(["u"])
        await service.subscribe(["d"])
        await service.subscribe(["w"])                       # keeps the old connection busy, as a marker
        assert await _until(lambda: "w" in old["assets"] and "d" in service.order_books.books
                            and "w" in service.order_books.books)
        new = channel.open_with("d")[0]
        assert new is not old
        stale = [
            _price_change(("u", "0.59", "50", "SELL"), ("d", "0.41", "50", "BUY")),
            json.dumps({"event_type": "price_change", "market": "m",            # not in the usual key order
                        "price_changes": [{"side": "SELL", "size": "7", "price": "0.55", "asset_id": "d"}]}),
            {**_book("d"), "bids": [{"price": "0.30", "size": "1"}]},
            {"event_type": "last_trade_price", "asset_id": "d", "market": "m", "price": "0.5", "side": "BUY",
             "size": "3"},
            {"event_type": "best_bid_ask", "asset_id": "d", "market": "m", "best_bid": "0.30", "best_ask": "0.70"},
            _price_change(("w", "0.33", "1", "BUY")),
        ]
        for event in stale:
            await channel.send(old, event)
        for event in (_price_change(("d", "0.42", "5", "BUY")),
                      {"event_type": "last_trade_price", "asset_id": "d", "market": "m", "price": "0.5",
                       "side": "SELL", "size": "4"},
                      {"event_type": "best_bid_ask", "asset_id": "d", "market": "m", "best_bid": "0.48",
                       "best_ask": "0.52"}):
            await channel.send(new, event)
        books = service.order_books.books
        assert await _until(lambda: 0.33 in books["w"].bids and 0.42 in books["d"].bids and prices)
        await asyncio.sleep(0.05)
        state = dict(books["d"].bids), dict(books["d"].asks), trades, [p["best_bid"] for p in prices]
        await service.stop()
        channel.stop()
        return state

    bids, asks, trades, best_bids = asyncio.run(run())
    assert bids == {0.48: 10.0, 0.42: 5.0} and asks == {0.52: 20.0}
    assert [t["side"] for t in trades] == ["SELL"] and best_bids == [0.48]


def test_an_idle_connection_does_not_keep_the_wait_of_old_failures(monkeypatch):
    async def run():
        channel = FakeChannel()
        url = await channel.start()
        service = _service(monkeypatch, url, connections=1, RECONNECT_DELAY_INITIAL=0.3)
        conn = service._connections[0]
        channel.refuse_with = 429
        await service.subscribe(["a"])
        await service.start()
        assert await _until(lambda: conn.reconnect_delay >= 1.2)    # failed 3 times: 0.3, 0.6, 1.2 s
        await service.unsubscribe(["a"])
        channel.refuse_with = None
        await asyncio.sleep(max(0.0, conn.retry_at - time.monotonic()) + 0.05)
        started = time.monotonic()
        await service.subscribe(["b"])
        assert await _until(lambda: channel.open_with("b"))
        waited = time.monotonic() - started
        await service.stop()
        channel.stop()
        return waited

    assert asyncio.run(run()) < 0.5      # the 1.2 s wait was already over


def test_new_assets_avoid_a_connection_that_waits_after_failures(monkeypatch):
    service = _service(monkeypatch, "ws://127.0.0.1:9/ws/market", connections=2)
    first, second = service._connections
    first.is_connected = True
    first.assets.update({"a", "b"})
    second.retry_at = time.monotonic() + 30
    assert service._place("n") is first
    assert first.foreign == set() and second.foreign == {"n"}
    second.retry_at = 0.0
    assert service._place("m") is second and first.foreign == {"m"}
    first.is_connected = False
    first.retry_at = second.retry_at = time.monotonic() + 30
    assert service._place("k") is second                         # all wait: the fewest assets


def test_market_open_is_the_state_of_the_connection_that_carries_the_market(monkeypatch):
    """A close is per connection: is_connected stays True while another connection is open, market_open answers
    for the token's own connection (or its pair's); an unknown token falls back to is_connected."""
    service = _service(monkeypatch, "ws://127.0.0.1:9/ws/market", connections=2)
    first, second = service._connections
    first.is_connected = second.is_connected = True
    service.order_books.link_pair("a", "b")
    assert service._place("a") is first
    service._place("c")
    first.is_connected = False
    assert service.is_connected and not service.market_open("a") and not service.market_open("b")
    assert service.market_open("c") and service.market_open("zz")
    second.is_connected = False
    assert not service.market_open("zz")


def test_each_connection_sends_a_text_ping_and_drops_the_pong(monkeypatch):
    async def run():
        channel = FakeChannel()
        url = await channel.start()
        service = _service(monkeypatch, url, connections=1, TEXT_PING_INTERVAL=0.05)
        seen = []
        real = service._handle_messages
        service._handle_messages = lambda messages, skip=(): (seen.extend(messages), real(messages, skip))
        await service.subscribe(["a"])
        await service.start()
        assert await _until(lambda: channel.open_with("a"))
        conn = channel.open_with("a")[0]
        for _ in range(3):                           # the channel's answers to our PINGs
            await conn["ws"].send("PONG")
        assert await _until(lambda: len(conn.get("pings", [])) >= 2)
        await service.stop()
        channel.stop()
        return conn["pings"], [m for m in seen if m == "PONG"]

    pings, pongs = asyncio.run(run())
    assert len(pings) >= 2 and pongs == []


def test_the_prints_connection_forwards_only_the_paired_tokens_prints(monkeypatch):
    """The channel sends a token's prints only to its subscribers: the prints connection carries the paired token,
    forwards its `last_trade_price` events, and drops its book and price changes."""
    async def run():
        channel = FakeChannel()
        url = await channel.start()
        service = _service(monkeypatch, url, connections=1)
        trades = []
        service.set_trade_callback(trades.append)
        service.order_books.link_pair("up1", "down1")
        await service.subscribe(["up1"])
        await service.start()
        await service.set_print_assets({"up1", "down1"})            # a subscribed token is never a print asset
        assert await _until(lambda: channel.open_with("down1"))
        prints = channel.open_with("down1")[0]
        assert prints["assets"] == ["down1"] and channel.open_with("up1")[0] is not prints
        await channel.send(prints, _price_change(("down1", "0.40", "5", "BUY"), ("up1", "0.61", "5", "SELL")))
        await channel.send(prints, {"event_type": "last_trade_price", "asset_id": "down1", "market": "m",
                                    "price": "0.40", "size": "12", "side": "SELL"})
        await channel.send(prints, {"event_type": "last_trade_price", "asset_id": "other", "market": "m",
                                    "price": "0.50", "size": "1", "side": "BUY"})
        assert await _until(lambda: trades)
        await asyncio.sleep(0.05)
        books = (service.order_books.top("up1"), "down1" in service.order_books.books)
        await service.set_print_assets(set())
        assert await _until(lambda: not channel.open_with("down1"))
        await service.stop()
        channel.stop()
        return trades, books

    trades, (up_top, down_book) = asyncio.run(run())
    assert trades == [{"asset_id": "down1", "side": "SELL", "price": 0.40, "size": 12.0}]
    assert up_top == (0.48, 0.52) and not down_book            # the prints connection changed no book
