"""The per-second Binance index gives exactly the numbers of the plain walk over every held tick."""

import math
import os
import random
import sys

SERVER_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), *[".."] * 5))
if SERVER_DIR not in sys.path:
    sys.path.insert(0, SERVER_DIR)

from _workers.services.strategies.lab.signals import BINANCE_STALE_S, Signals  # noqa: E402


def _walk_binance_at(ticks, t):
    if not ticks or ticks[0][0] > t:
        return None
    for rcv, p in reversed(ticks):
        if rcv <= t:
            return p if rcv >= t - BINANCE_STALE_S else None
    return None


def _walk_sigma_bp(ticks, t, horizon, window):
    if not ticks or ticks[0][0] > t - window / 2:
        return None
    per_second = {}
    for rcv, p in ticks:
        if t - window <= rcv <= t:
            per_second[int(rcv)] = p
    seconds = sorted(per_second)
    if len(seconds) < 30:
        return None
    rets = [math.log(per_second[b] / per_second[a]) / math.sqrt(b - a) for a, b in zip(seconds, seconds[1:])]
    var = sum(r * r for r in rets) / len(rets)
    return math.sqrt(var * horizon) * 1e4


def _run(seed, out_of_order):
    rng = random.Random(seed)
    signals = Signals()
    t, px, checked = 1_700_000_000.0, 60_000.0, 0
    for step in range(6000):
        t += rng.expovariate(8.0) if rng.random() > 0.01 else rng.uniform(5, 40)   # some gaps
        px *= math.exp(rng.gauss(0, 2e-4))
        rcv = t - (rng.uniform(0, 3) if out_of_order and rng.random() < 0.05 else 0.0)
        signals.record("btc", {"stream": "spot", "value": px, "received_timestamp": rcv * 1000})
        if step % 7:
            continue
        ticks = signals._binance["btc"]
        for q in (t, t - rng.uniform(0, 2), t - rng.uniform(0, 300), t + rng.uniform(0, 8)):
            assert signals.binance_at("btc", q) == _walk_binance_at(ticks, q)
            horizon = rng.uniform(1, 3600)
            window = rng.choice((300.0, 300.0, 120.0, 0.5))
            assert signals._sigma_bp("btc", q, horizon, window) == _walk_sigma_bp(ticks, q, horizon, window)
            checked += 1
    return checked


def test_index_matches_the_walk_with_ticks_in_order():
    assert _run(1, out_of_order=False) > 3000


def test_index_matches_the_walk_with_ticks_out_of_order():
    assert _run(2, out_of_order=True) > 3000
