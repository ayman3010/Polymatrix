"""The price paths add no waiting of their own: queue hand-off, direct Binance trades, clock wake."""

import asyncio
import os
import sys
import time

SERVER_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), *[".."] * 4))
if SERVER_DIR not in sys.path:
    sys.path.insert(0, SERVER_DIR)

from _workers.services.streams.crypto_price_stream_service import CryptoPriceStreamService  # noqa: E402
from _workers.services.streams.polymarket_data_stream_service import PolymarketDataStreamService  # noqa: E402


def test_price_update_reaches_callback_without_batch_wait():
    async def run():
        service = PolymarketDataStreamService()
        seen = []

        async def callback(condition_id, price_data):
            seen.append((condition_id, time.perf_counter() - price_data["queued"]))

        service.set_price_update_callback(callback)
        service.is_running = True
        service._price_update_queue = asyncio.Queue()
        task = asyncio.create_task(service._process_price_update_queue())
        for i in range(3):
            await service._price_update_queue.put((f"c{i}", {"queued": time.perf_counter()}))
            await asyncio.sleep(0)
            await asyncio.sleep(0)
        service.is_running = False
        task.cancel()
        return seen

    seen = asyncio.run(run())
    assert [c for c, _ in seen] == ["c0", "c1", "c2"]
    assert max(delay for _, delay in seen) < 0.004   # the old processor held each update 5 ms


def _trade(symbol, price, t):
    return {"e": "aggTrade", "E": t + 1, "s": symbol.upper(), "p": str(price), "T": t}


def test_direct_binance_is_off_by_default_and_keeps_rtds_spot(monkeypatch):
    monkeypatch.delenv("BINANCE_DIRECT_FEED", raising=False)
    service = CryptoPriceStreamService(["btcusdt"])
    assert service.binance_direct is False and service._rtds_binance is True
    monkeypatch.setenv("BINANCE_DIRECT_FEED", "1")
    service = CryptoPriceStreamService(["btcusdt"])
    assert service.binance_direct is True and service._rtds_binance is False
    # The recorder never takes Binance at all.
    assert CryptoPriceStreamService(["btcusdt"], include_binance=False).binance_direct is False


def test_direct_binance_trade_has_rtds_spot_shape():
    service = CryptoPriceStreamService(["btcusdt"], binance_direct=True)
    update = service._normalize_binance_trade(_trade("btcusdt", 65000.5, 1_000), 1_020)
    assert update["topic"] == "crypto_prices" and update["stream"] == "spot" and update["source"] == "binance"
    assert update["symbol"] == "btcusdt" and update["value"] == 65000.5
    assert update["timestamp"] == 1_000 and update["received_timestamp"] == 1_020
    assert service._normalize_binance_trade(_trade("adausdt", 1.0, 1_000), 1_020) is None


def test_direct_binance_sends_new_prices_at_once_and_holds_bursts(monkeypatch):
    monkeypatch.setenv("BINANCE_DIRECT_MIN_INTERVAL_MS", "30")

    async def run():
        service = CryptoPriceStreamService(["btcusdt"], binance_direct=True)
        service.is_running = True
        sent = []

        async def on_price(update):
            sent.append((update["value"], time.perf_counter()))

        service.set_price_update_callback(on_price)
        start = time.perf_counter()
        for i, price in enumerate([100.0, 100.0, 101.0, 102.0, 103.0]):
            n = service._normalize_binance_trade(_trade("btcusdt", price, i), i)
            await service._on_binance_trade(n)
        await asyncio.sleep(0.06)
        # A quiet spell, then a new price: no hold.
        await service._on_binance_trade(service._normalize_binance_trade(_trade("btcusdt", 104.0, 9), 9))
        return start, sent

    start, sent = asyncio.run(run())
    values = [v for v, _ in sent]
    assert values == [100.0, 103.0, 104.0]          # repeats dropped, burst kept to its latest price
    assert sent[0][1] - start < 0.005              # the first move is not held
    assert 0.025 < sent[1][1] - start < 0.06       # the burst goes out when the hold ends


def _clock_turns(monkeypatch, on_events: bool):
    from _workers.services.monitoring.orderbook_monitor_service import OrderBookMonitorService

    if on_events:
        monkeypatch.setenv("STRATEGY_CLOCK_ON_EVENTS", "1")
        monkeypatch.setenv("STRATEGY_CLOCK_MIN_GAP_MS", "5")
    else:
        monkeypatch.delenv("STRATEGY_CLOCK_ON_EVENTS", raising=False)

    async def run():
        monitor = OrderBookMonitorService()
        turns = []

        async def on_clock(now):
            turns.append(time.perf_counter())

        monitor.strategy_manager.on_clock = on_clock
        monitor.is_running = True
        if monitor._clock_on_events:
            monitor._clock_wake = asyncio.Event()
        task = asyncio.create_task(monitor._clock_loop())
        await asyncio.sleep(0.03)
        woken_at = time.perf_counter()
        monitor._wake_clock()
        await asyncio.sleep(0.03)
        monitor.is_running = False
        task.cancel()
        return woken_at, turns

    woken_at, turns = asyncio.run(run())
    return [t - woken_at for t in turns if t > woken_at]


def test_clock_turn_follows_a_price_event_when_enabled(monkeypatch):
    after = _clock_turns(monkeypatch, on_events=True)
    assert after and after[0] < 0.01


def test_clock_keeps_its_100ms_turn_by_default(monkeypatch):
    assert _clock_turns(monkeypatch, on_events=False) == []


def test_direct_binance_feeds_the_model_features_once_a_second(monkeypatch):
    monkeypatch.setenv("BINANCE_DIRECT_MIN_INTERVAL_MS", "0")

    async def run():
        service = CryptoPriceStreamService(["btcusdt"], binance_direct=True)
        service.is_running = True
        prices, features = [], []

        async def on_price(update):
            prices.append(update["timestamp"])

        async def on_features(symbol, snapshot):
            features.append(snapshot["current_ts"])

        service.set_price_update_callback(on_price)
        service.set_feature_update_callback(on_features)
        for i in range(25):   # one trade every 100 ms, each at a new price
            t = 1_700_000_000_000 + 100 * i
            await service._on_binance_trade(service._normalize_binance_trade(_trade("btcusdt", 100.0 + i, t), t))
        return prices, features

    prices, features = asyncio.run(run())
    assert len(prices) == 25
    assert [t - features[0] for t in features] == [0, 1000, 2000]


def test_live_market_is_loaded_into_the_client_before_the_first_order():
    from _workers.services.execution.order_execution_service import OrderExecutionService

    class FakeClient:
        def __init__(self):
            self.loaded = []

        def warm_market(self, condition_id):
            from types import SimpleNamespace

            self.loaded.append(condition_id)
            return SimpleNamespace(tick_size=0.01, asset_ids=frozenset({"UP", "DOWN"}))

    async def run():
        service = OrderExecutionService()
        client = FakeClient()

        async def get_client(user_id):
            return client

        service._get_authenticated_client = get_client
        service.warm_live_order_path({("cond1", "user1")})
        service.warm_live_order_path({("cond1", "user1")})   # once per market and user
        await asyncio.sleep(0.05)
        return service, client

    service, client = asyncio.run(run())
    assert client.loaded == ["cond1"]
    assert service._tick_size_cache == {"UP": 0.01, "DOWN": 0.01}
    assert service._live_seen_at is not None


def _price_change_text(market, entries, order=("asset_id", "price", "size", "side", "hash", "best_bid", "best_ask")):
    import json
    changes = [{k: {"asset_id": a, "price": p, "size": s, "side": side, "hash": "ab", "best_bid": "0.4",
                    "best_ask": "0.6"}[k] for k in order} for a, p, s, side in entries]
    return json.dumps({"market": market, "price_changes": changes, "timestamp": "1", "event_type": "price_change"},
                      separators=(",", ":"))


def test_price_change_text_fast_path_matches_the_json_path():
    import json
    import random
    from _workers.services.streams.order_book_state import Book

    rng = random.Random(3)
    fast, slow = PolymarketDataStreamService(), PolymarketDataStreamService()
    for svc in (fast, slow):
        svc.order_books.books["A"] = Book()
        svc.order_books.books["B"] = Book()
    for _ in range(3000):
        entries = [(rng.choice("ABC"), f"{rng.randrange(1, 100) / 100:g}", rng.choice(["0", f"{rng.uniform(1, 900):.2f}"]),
                    rng.choice(["BUY", "SELL", "buy"])) for _ in range(rng.randrange(1, 4))]
        text = _price_change_text("0xm", entries)
        assert fast._apply_price_change_text(text) is True
        slow._apply_book_event(json.loads(text))
    for token in "AB":
        assert fast.order_books.books[token].bids == slow.order_books.books[token].bids
        assert fast.order_books.books[token].asks == slow.order_books.books[token].asks


def test_price_change_text_fast_path_leaves_other_frames_to_json():
    svc = PolymarketDataStreamService()
    reordered = _price_change_text("0xm", [("A", "0.5", "10", "BUY")], order=("price", "asset_id", "size", "side"))
    assert svc._apply_price_change_text(reordered) is False
    assert svc._apply_price_change_text('[' + _price_change_text("0xm", [("A", "0.5", "10", "BUY")]) + ']') is False
    assert svc._apply_price_change_text('{"event_type":"best_bid_ask","asset_id":"A","best_bid":"0.4"}') is False
    assert svc._apply_price_change_text(_price_change_text("0xm", [("A", "x", "10", "BUY")])) is False
    assert svc._apply_price_change_text(b"{}") is False


def test_socket_reads_in_runs_give_the_books_of_one_frame_at_a_time():
    """Mixed frames (books, odd key orders, bad numbers, trades) handed over in reads of any size."""
    import json
    import random

    rng = random.Random(5)
    frames = []
    for i in range(4000):
        roll = rng.random()
        if roll < 0.03:
            frames.append(json.dumps([{"event_type": "book", "asset_id": rng.choice("AB"), "market": "0xm",
                                       "bids": [{"price": "0.4", "size": "5"}], "asks": [{"price": "0.6", "size": "7"}]}]))
            continue
        entries = [(rng.choice("ABC"), f"{rng.randrange(1, 100) / 100:g}", rng.choice(["0", f"{rng.uniform(1, 900):.2f}"]),
                    rng.choice(["BUY", "SELL", "buy"])) for _ in range(rng.randrange(1, 4))]
        if roll < 0.05:
            frames.append(_price_change_text("0xm", entries, order=("price", "asset_id", "size", "side")))
        elif roll < 0.06:
            frames.append(_price_change_text("0xm", [("A", "x", "1", "BUY")] + entries))
        elif roll < 0.08:
            frames.append(json.dumps({"event_type": "last_trade_price", "asset_id": "A", "price": "0.5", "side": "BUY",
                                      "size": "3", "market": "0xm"}))
        else:
            frames.append(_price_change_text("0xm", entries))
    batched, single = PolymarketDataStreamService(), PolymarketDataStreamService()
    i = 0
    while i < len(frames):
        n = rng.randrange(1, 40)
        batched._handle_messages(frames[i:i + n])
        i += n
    for text in frames:
        single._apply_book_event(json.loads(text)) if not text.startswith("[") else [single._apply_book_event(m) for m in json.loads(text)]
    for token in "AB":
        assert batched.order_books.books[token].bids == single.order_books.books[token].bids
        assert batched.order_books.books[token].asks == single.order_books.books[token].asks


def test_direct_binance_trade_carries_the_perf_counter_of_its_receive(monkeypatch):
    """The tick-to-trade start: each direct Binance trade carries time.perf_counter() at ws.recv."""
    import types

    service = CryptoPriceStreamService(["btcusdt"], binance_direct=True)
    sent = []

    class Socket:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def recv(self):
            if sent or service._binance_sent:
                service.is_running = False
                await asyncio.sleep(3600)
            return '{"data": {"e": "aggTrade", "E": 2, "s": "BTCUSDT", "p": "65000.5", "T": 1}}'

    monkeypatch.setitem(sys.modules, "websockets", types.SimpleNamespace(connect=lambda *a, **k: Socket()))

    async def on_price(update):
        sent.append((update, time.perf_counter()))

    async def run():
        service.set_price_update_callback(on_price)
        service.is_running = True
        before = time.perf_counter()
        task = asyncio.create_task(service._binance_loop())
        while not sent:
            await asyncio.sleep(0.001)
        task.cancel()
        return before

    before = asyncio.run(run())
    update, at = sent[0]
    assert before <= update["received_perf"] <= at
