"""The binance_at memo gives exactly the answers of the plain walk over the held ticks, between and across ticks."""

import os
import random
import sys

SERVER_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), *[".."] * 5))
if SERVER_DIR not in sys.path:
    sys.path.insert(0, SERVER_DIR)

from _workers.services.strategies.lab.signals import AT_MEMO_MAX, BINANCE_STALE_S, Signals  # noqa: E402


def _walk_binance_at(ticks, t):
    if not ticks or ticks[0][0] > t:
        return None
    for rcv, p in reversed(ticks):
        if rcv <= t:
            return p if rcv >= t - BINANCE_STALE_S else None
    return None


def _run(seed, out_of_order):
    rng = random.Random(seed)
    signals = Signals()
    now = {"btc": 1_700_000_000.0, "eth": 1_700_000_000.0}
    px = {"btc": 60_000.0, "eth": 2_500.0}
    asked = {"btc": [], "eth": []}
    checked = 0
    for step in range(4000):
        coin = "btc" if rng.random() < 0.7 else "eth"
        now[coin] += rng.expovariate(7.0) if rng.random() > 0.01 else rng.uniform(5, 40)       # some gaps
        px[coin] *= 1 + rng.gauss(0, 2e-4)
        rcv = now[coin] - (rng.uniform(0, 3) if out_of_order and rng.random() < 0.05 else 0.0)
        if rng.random() < 0.01:
            signals.record(coin, {"stream": "spot", "received_timestamp": rcv * 1000})      # no value: ignored
        else:
            signals.record(coin, {"stream": "spot", "value": px[coin], "received_timestamp": rcv * 1000})
        if rng.random() < 0.05:
            signals.record(coin, {"stream": "chainlink_spot", "value": px[coin], "timestamp": int(rcv) * 1000,
                                  "received_timestamp": rcv * 1000})
        # Several clock turns between ticks, each asking the same times many times, for both coins.
        for _ in range(rng.randint(0, 4)):
            for c in ("btc", "eth"):
                t = now[c] + rng.uniform(-0.5, 0.5)
                fresh = [t, t - 10, t - 1, float(int(t)), int(t), t + 6, now[c] - BINANCE_STALE_S]
                ticks = signals._binance.get(c)
                if ticks:
                    fresh.append(ticks[-1][0])                                       # a receipt time exactly
                asked[c] = (asked[c] + fresh)[-40:]
                for q in rng.sample(asked[c], min(len(asked[c]), 12)) + fresh:
                    got = signals.binance_at(c, q)
                    assert got == _walk_binance_at(ticks, q), (c, q)
                    assert got == signals._binance_at(c, q)
                    checked += 1
                assert len(signals._at_memo.get(c, ())) <= AT_MEMO_MAX
    return checked


def test_memo_matches_the_walk_with_ticks_in_order():
    assert _run(1, out_of_order=False) > 20000


def test_memo_matches_the_walk_with_ticks_out_of_order():
    assert _run(2, out_of_order=True) > 20000


def test_memo_is_dropped_by_a_tick_of_its_coin_only():
    signals = Signals()
    signals.record("btc", {"stream": "spot", "value": 100.0, "received_timestamp": 1000_000})
    signals.record("eth", {"stream": "spot", "value": 10.0, "received_timestamp": 1000_000})
    assert signals.binance_at("btc", 1001.0) == 100.0 and signals.binance_at("eth", 1001.0) == 10.0
    signals.record("btc", {"stream": "spot", "value": 101.0, "received_timestamp": 1000_500})
    assert signals.binance_at("btc", 1001.0) == 101.0                   # the new tick is seen at once
    assert "eth" in signals._at_memo and signals.binance_at("eth", 1001.0) == 10.0
