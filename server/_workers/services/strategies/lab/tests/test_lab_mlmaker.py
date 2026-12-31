"""ML maker quote filter mlmaker_v1 (strategy-lab/mechanism_ml_maker_protect.md): the frozen model, the features
the bot computes for it, and the quote cadence."""
import math
from types import SimpleNamespace

from _workers.services.streams.order_book_state import OrderBookState
from _workers.services.strategies.lab import ml_maker, rules
from _workers.services.strategies.lab.signals import Signals


def test_frozen_model_loads_with_its_hash_and_feature_list():
    fm = ml_maker.FrozenModel()
    assert len(fm.features) == 25 and fm.threshold == 0.0
    assert "mom_perp_trade_0.25" in fm.flip and "queue" not in fm.flip and "sold_1s" not in fm.flip
    assert math.isfinite(fm.score({}))                 # every feature missing: NaN reads as 0


def test_tree_model_reads_nan_as_zero_and_walks_default_left():
    text = "\n".join([
        "tree", "feature_names=a b", "",
        "Tree=0", "num_leaves=2", "split_feature=0", "threshold=1.5", "decision_type=2",
        "left_child=-1", "right_child=-2", "leaf_value=-1 2", "",
    ])
    m = ml_maker.TreeModel(text)
    assert m.predict([1.0, 0.0]) == -1 and m.predict([2.0, 0.0]) == 2 and m.predict([float("nan"), 0.0]) == -1


def test_book_state_keeps_prints_of_both_tokens():
    clock = [100.0]
    books = OrderBookState(clock=lambda: clock[0])
    books.apply({"event_type": "last_trade_price", "asset_id": "UP", "side": "SELL", "price": "0.5", "size": "7"})
    clock[0] = 101.5
    books.note_trade({"asset_id": "DN", "side": "BUY", "price": 0.5, "size": 3.0})
    assert books.trades_in("UP", 1.0) == [] and books.trades_in("UP", 2.0) == [("SELL", 0.5, 7.0)]
    assert books.trades_in("DN", 1.0) == [("BUY", 0.5, 3.0)]
    clock[0] = 110.0
    books.note_trade({"asset_id": "UP", "side": "BUY", "price": 0.5, "size": 1.0})
    assert books.trades_in("UP", 60.0) == [("BUY", 0.5, 1.0)]        # older than TRADES_KEPT_S: dropped
    books.discard(["UP"])
    assert books.trades_in("UP", 60.0) == []


class _Books:
    def __init__(self, trades):
        self.trades = trades

    def changes_in(self, token, seconds):
        return 12

    def quote_age_s(self, token):
        return 0.25

    def trades_in(self, token, seconds):
        return [(s, p, q) for t, s, p, q in self.trades.get(token, ()) if t <= seconds]


def _view(now=100.2, up_bid=0.40, up_ask=0.41, state=None, books=None):
    return rules.View(signals=None, coin="btc", start=0, end=300, now=now, up_bid=up_bid, up_ask=up_ask,
                      up_bid_size=200.0, up_ask_size=50.0, state={} if state is None else state,
                      books=books or _Books({}), tokens=("UP", "DN"))


def test_decide_flips_directional_features_for_the_down_token(monkeypatch):
    monkeypatch.setattr(ml_maker, "binance_features",
                        lambda *a: {"mom_perp_trade_1": 2.0, "gap_perp_trade": -1.5, "delta_bp": 3.0})
    books = _Books({"UP": [(0.5, "SELL", 0.40, 10.0), (3.0, "BUY", 0.41, 4.0)], "DN": [(0.8, "BUY", 0.60, 6.0)]})
    _, rows = ml_maker.decide(_view(books=books))
    up, dn = rows["U"]["x"], rows["D"]["x"]
    assert up["mom_perp_trade_1"] == 2.0 and dn["mom_perp_trade_1"] == -2.0
    assert up["gap_perp_trade"] == -1.5 and dn["gap_perp_trade"] == 1.5
    assert up["pm_imb"] == 0.6 and dn["pm_imb"] == -0.6                       # (200 - 50) / 250
    assert up["pm_flow5"] == -12.0 and dn["pm_flow5"] == 12.0                 # Up: -10 sold, +4 bought, -6 Down bought
    assert up["sold_1s"] == 16.0 and up["bought_1s"] == 0.0                   # Up sells + Down buys in 1 s
    assert dn["sold_1s"] == 0.0 and dn["bought_1s"] == 16.0
    assert up["queue"] == 200.0 and dn["queue"] == 50.0 and dn["bid"] == 0.59
    assert up["n_chg_500"] == 24.0 and up["age_book_ms"] == 250.0 and up["n_trades_5s"] == 3.0
    assert up["tte_s"] == 200.0 and abs(up["spread_c"] - 1.0) < 1e-9
    assert up["q_chg_1s"] is None                                             # no sample 1 s ago yet
    fm = ml_maker.model()
    assert rows["U"]["score"] == round(fm.score({k: (v if v is not None else float("nan")) for k, v in up.items()}), 4)


def test_quote_pulls_at_each_new_second_then_decides_once(monkeypatch):
    calls = []

    def fake_decide(v):
        calls.append(v.now)
        return {"U": (v.up_bid, 5.0)}, {"U": {"score": 0.5, "x": {}}}

    monkeypatch.setattr(ml_maker, "decide", fake_decide)
    monkeypatch.setattr(ml_maker, "_log", lambda *a: None)
    state = {}
    assert ml_maker.quote(_view(now=100.0, state=state)) == {"U": (0.40, 5.0)}
    assert ml_maker.quote(_view(now=100.5, state=state)) == {"U": (0.40, 5.0)}   # held for the second
    assert ml_maker.quote(_view(now=101.0, state=state)) == {}                   # new second: pull first
    assert ml_maker.quote(_view(now=101.1, state=state)) == {"U": (0.40, 5.0)}   # then decide again
    assert calls == [100.0, 101.1]
    assert ml_maker.quote(_view(now=290.5, state=state)) == {}                   # last 10 s: no quote


def test_binance_features_follow_the_live_fair_value():
    sig = Signals()
    for s in range(0, 400):                                  # Chainlink reports, flat at 100 (received 0.5 s late)
        for stream in ("chainlink_spot", "chainlink_twap"):
            sig.record("btc", {"stream": stream, "value": 100.0, "timestamp": s * 1000,
                               "received_timestamp": s * 1000 + 500, "window_seconds": 60})
    for feed in ("spot", "perp_spot"):
        for i in range(0, 3900):                             # Binance ticks every 0.1 s, a 2 bp rise at 395 s
            t = i / 10.0
            sig.record("btc", {"stream": feed, "value": 100.0 * (1.0002 if t >= 395.0 else 1.0),
                               "received_timestamp": t * 1000})
    out = ml_maker.binance_features(sig, "btc", 300, 600, 389.9, 0.50)
    assert abs(out["mom_spot_trade_1"]) < 1e-9 and abs(out["mom_perp_trade_5"]) < 1e-9
    later = ml_maker.binance_features(sig, "btc", 300, 600, 389.9, 0.50)
    assert later == out                                       # repeatable (memo)
    up = ml_maker.binance_features(sig, "btc", 300, 600, 389.95, 0.50)
    assert set(up) >= {"gap_spot_trade", "gap_perp_trade", "delta_bp"}
    assert up["delta_bp"] > 0


def test_a_lab_window_quotes_the_tokens_the_model_keeps(monkeypatch):
    """End to end in the lab strategy: the view carries the books and tokens, a positive score posts at the best
    bid, and the next second pulls the bid before it decides again."""
    import asyncio

    from _workers.services.strategies.lab.tests.test_lab import _book, _setup, _turn
    from _workers.services.strategies.lab.tests.test_lab_protmaker import _paper_delays

    strat, books, executor, booked, _, start, end = _setup("btc_lab_mlmaker_5m")
    _paper_delays(monkeypatch, strat, post=0.0, cancel=0.0)
    seen = []

    def fake_decide(v):
        seen.append((v.tokens, v.books is books, v.up_bid_size, v.up_ask_size))
        return {"U": (v.up_bid, 5.0)}, {}

    monkeypatch.setattr(ml_maker, "decide", fake_decide)
    t = start + 60

    async def run():
        books.apply(_book("UP", 0.47, 0.48, bid_size=300.0, ask_size=40.0))
        await _turn(strat, t)
        window = strat._windows[("s1", "c")]
        assert {k: p.price for k, p in window.resting.items()} == {"U": 0.47}
        await _turn(strat, t + 1.0)                      # new second: pulled
        assert window.resting == {}
        await _turn(strat, t + 1.1)                      # decided again: posted again
        assert {k: p.price for k, p in window.resting.items()} == {"U": 0.47}

    asyncio.run(run())
    assert seen[0][1] and seen[0][2:] == (300.0, 40.0) and len(seen) == 2


def test_queue_change_reads_the_last_size_at_our_price_one_second_ago():
    state = {}
    for now, bid, size in ((98.9, 0.40, 150.0), (99.0, 0.39, 80.0), (99.5, 0.40, 120.0), (100.2, 0.40, 200.0)):
        v = _view(now=now, up_bid=bid, up_ask=round(bid + 0.01, 2), state=state)
        v.up_bid_size = size
        ml_maker._sample_queues(v)
    assert ml_maker._q_change(state, "U", 100.2, 0.40, 200.0) == 50.0          # 98.9 at 0.40 (99.5 is too recent)
    assert math.isnan(ml_maker._q_change(state, "U", 100.2, 0.42, 200.0))      # never seen at 0.42
