"""Skipped idle ticks: the taker rules pass on them, and whole windows decide as when every tick ran."""

import asyncio
import os
import random
import sys
from datetime import datetime, timezone
from types import SimpleNamespace

SERVER_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), *[".."] * 5))
if SERVER_DIR not in sys.path:
    sys.path.insert(0, SERVER_DIR)

from _workers.services.strategies import lab_strategy  # noqa: E402
from _workers.services.strategies.lab import rules  # noqa: E402
from _workers.services.strategies.lab import stale_ask  # noqa: E402
from _workers.services.strategies.lab.signals import Signals  # noqa: E402
from _workers.services.strategies.lab_strategy import LabStrategy  # noqa: E402
from _workers.services.streams.order_book_state import OrderBookState  # noqa: E402


def _at(*ymdh):
    return int(datetime(*ymdh, tzinfo=timezone.utc).timestamp())


HOURS = [_at(2026, 10, 13, 14), _at(2026, 10, 14, 9), _at(2026, 10, 13, 3), _at(2026, 10, 17, 14)]   # 2 quiet


def _spot(signals, t, price):
    signals.record("btc", {"stream": "spot", "value": price, "received_timestamp": int(t * 1000)})


def test_idle_ticks_pass_and_write_nothing():
    """Whenever a window's idle test holds, its rule returns None and leaves the state as it was."""
    rng = random.Random(5)
    strat = LabStrategy(None)
    seen = {True: 0, False: 0}
    for _ in range(3000):
        start = rng.choice(HOURS)
        end = start + 3600
        name = rng.choice(["hourend", "staleask"])
        rows = {tok: {"token_id": tok, "strat_name": f"btc_lab_{name}_1h"} for tok in "UD"}
        window = strat._make_window(start, end, "btc", rows)
        signals = Signals()
        first = start + rng.choice([-6, -1, 0.5, 1, 3, 20, 40])
        for k in range(rng.randrange(0, 60)):
            _spot(signals, first + k * rng.choice([0.5, 1, 4, 7]), 60000 * (1 + rng.gauss(0, 1e-4)))
        if rng.random() < 0.3:
            window.state["open"] = 60000.0
        now = rng.choice([start + rng.uniform(0, 40), start + rng.uniform(0, 3600), end - rng.uniform(0, 12),
                          start + 30, end - rules.HOUREND_S, start + 2])
        idle = window.idle(window, now)
        seen[idle] += 1
        if idle:
            before = repr(window.state)
            view = rules.View(signals=signals, coin="btc", start=start, end=end, now=now, up_bid=0.97,
                              up_ask=0.98, state=window.state)
            assert window.taker.decide(view) is None and repr(window.state) == before and view._cache == {}
    assert seen[True] > 1000 and seen[False] > 300


class _EveryTick(LabStrategy):
    """The old strategy: no tick is skipped."""

    def _make_window(self, start, end, coin, rows):
        window = super()._make_window(start, end, coin, rows)
        window.idle = None
        return window


def _strategy(cls, name, end, books, executor):
    taken = []

    def row(oid, outcome, token):
        return {"id": oid, "outcome": outcome, "token_id": token, "status": "started", "strat_id": "s1",
                "strat_name": name, "order_size_usdc": 5.0, "live_trading": False,
                "market_slug": "btc-updown-x", "expires_at": datetime.fromtimestamp(end, timezone.utc)}

    async def handle_triggered(order, price, price_data):
        taken.append((order["id"], price, dict(price_data)))

    monitor = SimpleNamespace(
        active_orders={"c": {"UP": [row("u1", "up", "UP")], "DN": [row("d1", "down", "DN")]}},
        websocket_service=SimpleNamespace(order_books=books), resting_order_executor=executor,
        _as_utc=lambda dt: dt, _handle_triggered_order=handle_triggered,
    )
    strat = cls(monitor)
    strat.signals = Signals()
    return strat, taken


def _times(rng, start, end):
    times = [start + rng.uniform(-5, 45) for _ in range(rng.randrange(20, 120))]
    times += [start + rng.uniform(0, end - start) for _ in range(rng.randrange(20, 80))]
    times += [end - rng.uniform(-3, 14) for _ in range(rng.randrange(20, 150))]
    times += [start + 2, start + 30, end - rules.HOUREND_S, end - 1]
    return sorted(times)


def _run(seed):
    rng = random.Random(seed)
    name, minutes = rng.choice([("hourend", 60), ("hourend", 60), ("hourend", 60), ("staleask", 5)])
    start = rng.choice(HOURS) + (0 if minutes == 60 else 300 * rng.randrange(0, 12))
    end = start + 60 * minutes
    books = OrderBookState()
    executor = None if rng.random() < 0.2 else object()
    old, old_taken = _strategy(_EveryTick, f"btc_lab_{name}_{minutes}m".replace("_60m", "_1h"), end, books, executor)
    new, new_taken = _strategy(LabStrategy, f"btc_lab_{name}_{minutes}m".replace("_60m", "_1h"), end, books, executor)
    feed_from = start + rng.choice([-6, -1, 0.5, 3, 40])
    drift = rng.choice([5e-4, -5e-4, 2e-5])
    spot = [(t, t, 60000 * (1 + drift * max(t - start, 0) / 3600 + rng.gauss(0, 2e-6)))
            for t in sorted(feed_from + rng.uniform(0, end - feed_from + 2) for _ in range(rng.randrange(200, 900)))]
    spot += [(end - 20 + k * 0.5,) * 2 + (60000 * (1 + drift),) for k in range(rng.choice([0, 40]))]
    for _ in range(rng.choice([0, 0, 1, 3])):      # a tick recorded late: the candle open turns up after the start
        spot.append((start + rng.uniform(3, 35), start + rng.uniform(-3, 1), 60000.0))
    spot.sort()
    flip_live = rng.random() < 0.1
    ticked = 0

    async def run():
        nonlocal ticked
        si = 0
        for now in _times(rng, start, end):
            while si < len(spot) and spot[si][0] <= now:
                for strat in (old, new):
                    _spot(strat.signals, *spot[si][1:])
                si += 1
            if rng.random() < 0.2:
                bid = rng.choice([0.01, 0.02, 0.5, 0.96, 0.97, 0.98])
                books.apply({"event_type": "book", "asset_id": "UP", "bids": [{"price": str(bid), "size": "100"}],
                             "asks": [{"price": str(round(bid + 0.01, 2)), "size": "100"}]})
            if flip_live and now > start + 600:
                for strat in (old, new):
                    strat.monitor_service.active_orders["c"]["UP"][0]["live_trading"] = None
            for strat in (old, new):
                await strat.on_clock(now)
                await asyncio.gather(*[t for t in asyncio.all_tasks() if t is not asyncio.current_task()])
            a, b = old._windows.get(("s1", "c")), new._windows.get(("s1", "c"))
            assert (a is None) == (b is None)
            if a is not None:
                assert (a.armed, a.done, repr(a.state)) == (b.armed, b.done, repr(b.state))
                ticked += a.ticks - b.ticks > 0
            assert repr(old_taken) == repr(new_taken)

    asyncio.run(run())
    return ticked, len(old_taken)


def test_windows_decide_as_with_every_tick():
    skipped = taken = 0
    for seed in range(40):
        s, t = _run(seed)
        skipped += s > 0
        taken += t
    assert skipped > 25 and taken >= 3


def test_only_known_rules_skip_ticks():
    """A rule gets idle ticks only through `_IDLE_TICKS`; every other taker and every maker ticks as before."""
    strat = LabStrategy(None)
    for name in list(rules.TAKER_RULES) + list(rules.MAKER_RULES):
        rows = {tok: {"token_id": tok, "strat_name": f"btc_lab_{name}_5m"} for tok in "UD"}
        window = strat._make_window(HOURS[0], HOURS[0] + 300, "btc", rows)
        if name == "hourend" or name in stale_ask.MARGINS:       # the stale-ask rules act on Binance events only
            assert window.idle is not None
        else:
            assert window.idle is None
    assert set(lab_strategy._IDLE_TICKS) == {rules._never, rules._hourend}


def test_a_view_that_raises_is_logged_on_every_tick(caplog):
    """No tick is skipped until a step has built its view: a broken window logs its error each tick, as before."""
    start = HOURS[0]
    end = start + 300
    counts = []
    for cls in (_EveryTick, LabStrategy):
        strat, _ = _strategy(cls, "btc_lab_staleask_5m", end, OrderBookState(), object())
        strat.monitor_service.active_orders["c"]["UP"][0]["order_size_usdc"] = "five"   # the view cannot read it
        caplog.clear()

        async def run():
            for k in range(40):
                await strat.on_clock(start + 1 + k * 5)
                await asyncio.gather(*[t for t in asyncio.all_tasks() if t is not asyncio.current_task()])

        asyncio.run(run())
        counts.append(sum(1 for r in caplog.records if r.levelname == "ERROR" and "step tick failed" in r.getMessage()))
    assert counts[0] == counts[1] > 30
