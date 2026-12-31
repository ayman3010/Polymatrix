"""Signal bid (strategy-lab/mechanism_signal_bid.md): after a 1 s Binance move of 0.3 bp toward a side, a 5-share bid
one tick above that side's best bid, kept 2 s at its price, cancelled on a move against the side."""
from _workers.services.strategies.lab import rules
from _workers.services.strategies.lab.tests.test_lab_protmaker import _signals, _view
from backtesting.strategies.spot10 import spot10_replay


def test_a_move_toward_a_side_bids_one_tick_over_its_best_bid():
    sig = _signals(move=0.2)
    assert rules._signalbid(_view(sig, 0.45, 0.48)) == {}                  # 0.2 bp: no trigger
    sig.move = 0.3
    assert rules._signalbid(_view(sig, 0.45, 0.48)) == {"U": (0.46, 5.0)}
    sig.move = -0.5
    assert rules._signalbid(_view(sig, 0.45, 0.48)) == {"D": (0.53, 5.0)}  # Down bid 0.52, ask 0.55
    sig.move = None
    assert rules._signalbid(_view(sig, 0.45, 0.48)) == {}


def test_never_at_or_over_the_ask():
    sig = _signals(move=1.0)
    assert rules._signalbid(_view(sig, 0.45, 0.46)) == {"U": (0.45, 5.0)}  # 1-tick spread: join the best bid
    state = {}
    assert rules._signalbid(_view(sig, 0.45, 0.48, state=state)) == {"U": (0.46, 5.0)}
    sig.move = 0.0
    assert rules._signalbid(_view(sig, 0.44, 0.46, now=100.5, state=state)) == {}   # the ask came down to the bid


def test_the_bid_keeps_its_price_for_2_s_after_the_last_trigger():
    sig, state = _signals(move=0.5), {}
    assert rules._signalbid(_view(sig, 0.45, 0.48, state=state)) == {"U": (0.46, 5.0)}
    sig.move = 0.1
    assert rules._signalbid(_view(sig, 0.46, 0.48, now=101.9, state=state)) == {"U": (0.46, 5.0)}  # our own bid on top
    assert rules._signalbid(_view(sig, 0.46, 0.48, now=102.0, state=state)) == {}
    sig.move = 0.5
    assert rules._signalbid(_view(sig, 0.45, 0.48, now=103.0, state=state)) == {"U": (0.46, 5.0)}
    assert rules._signalbid(_view(sig, 0.46, 0.48, now=104.5, state=state)) == {"U": (0.46, 5.0)}  # extended, same price
    assert rules._signalbid(_view(sig, 0.47, 0.49, now=104.6, state=state)) == {"U": (0.48, 5.0)}  # outbid: reprice
    sig.move = -0.3
    assert rules._signalbid(_view(sig, 0.47, 0.49, now=104.7, state=state)) == {"D": (0.52, 5.0)}  # against Up


def test_band_and_clip_settings():
    sig = _signals(move=1.0)
    assert rules._signalbid(_view(sig, 0.15, 0.20)) == {}                   # 0.16 under 20c
    assert rules._signalbid(_view(sig, 0.15, 0.20, params={"min_bid_cents": 10})) == {"U": (0.16, 5.0)}
    assert rules._signalbid(_view(sig, 0.80, 0.83)) == {}                   # 0.81 over 80c
    assert rules._signalbid(_view(sig, 0.45, 0.48, filled={"U": 15.0, "D": 0.0})) == {"U": (0.46, 5.0)}
    assert rules._signalbid(_view(sig, 0.45, 0.48, filled={"U": 20.0, "D": 0.0})) == {}
    assert rules._signalbid(_view(sig, 0.45, 0.48, filled={"U": 5.0, "D": 0.0}, params={"max_fills": 1})) == {}


def test_the_rule_is_registered_and_replayable():
    base, taker, maker, settings = rules.resolve("signalbid", {"max_fills": 2})
    assert base == "signalbid" and taker is None and maker.quote is rules._signalbid
    assert maker.begin(0, 300) == 5 and maker.stop(0, 300) == 270
    assert not (maker.on_spot or maker.inputs or maker.close or maker.scratch)
    assert settings == {"max_fills": 2}


def test_fill_skew_counts_the_1_s_move_toward_the_bought_side():
    times, prices = [0, 1_000_000, 2_000_000], [100.0, 100.0, 100.01]       # +1 bp in the last second
    assert spot10_replay._move_toward(times, prices, 2_000_000, "U") == 1.0
    assert spot10_replay._move_toward(times, prices, 2_000_000, "D") == -1.0
    assert spot10_replay._move_toward(times, prices, 500_000, "U") is None
    fills = [{"move_1s_bp": m} for m in (1.0, 0.5, 0.3, 0.1, -0.4, None)]
    assert spot10_replay.fill_skew(fills) == {"toward": 3, "against": 1, "ratio": 3.0}


# --- the fast order path (setting fast) ---------------------------------------------------------------------

import asyncio  # noqa: E402
import time  # noqa: E402

from _workers.services.strategies.lab import maker_delays  # noqa: E402
from _workers.services.strategies.lab.tests.test_lab import _book, _setup, _turn  # noqa: E402
from _workers.services.strategies.lab.tests.test_lab_protmaker import _spot  # noqa: E402


def test_signalbid_always_takes_the_fast_path():
    assert rules.resolve("signalbid", {})[2].fast
    assert rules.resolve("signalbid", {"fast": 0})[2].fast          # the old setting is ignored
    assert not rules.resolve("spot10", {"fast": 1})[2].fast


def _fast_bot(monkeypatch, delay, **settings):
    strat, books, executor, _, _, start, end = _setup("btc_lab_signalbid_5m")
    for rows in strat.monitor_service.active_orders["c"].values():
        rows[0]["updown_parameters"] = dict(settings)
    strat.signals = _signals(move=1.0)                     # Up is favoured
    monkeypatch.setattr(strat, "PAPER_ORDER_DELAYS", True)
    monkeypatch.setattr(maker_delays, "post_s", lambda rng=None, move_bp=None, rule=None: delay)
    monkeypatch.setattr(maker_delays, "cancel_s", lambda rng=None, move_bp=None, rule=None: delay)
    return strat, books, start


def test_a_fast_step_sends_both_sides_at_once_and_a_reprice_cancels_then_posts(monkeypatch):
    """Speed fixes (2026-11-15): live and twin alike, a side cancels its old bid before it posts the new one (one
    fill per side), and the two sides go out in parallel."""
    strat, books, start = _fast_bot(monkeypatch, 0.05)
    t = start + 60
    strat._now = lambda: t

    async def run():
        books.apply(_book("UP", 0.45, 0.48))
        await _turn(strat, t)
        window = strat._windows[("s1", "c")]
        first = {k: p.price for k, p in window.resting.items()}
        books.apply(_book("UP", 0.47, 0.50))               # outbid: the Up bid moves up a level
        began = time.monotonic()
        await _turn(strat, t + 0.5)
        reprice = time.monotonic() - began
        second = {k: p.price for k, p in window.resting.items()}
        strat.signals.move = -1.0                          # the move turns: cancel Up and post Down
        began = time.monotonic()
        await _turn(strat, t + 1.0)
        return first, second, {k: p.price for k, p in window.resting.items()}, reprice, time.monotonic() - began

    first, second, third, reprice, flip = asyncio.run(run())
    assert first == {"U": 0.46} and second == {"U": 0.48} and third == {"D": 0.51}
    assert reprice >= 0.1                                  # same side: the cancel (50 ms), then the post (50 ms)
    assert flip < 0.09                                     # Up cancel and Down post at once: one 50 ms delay


def test_a_binance_update_runs_a_fast_step_without_waiting_for_the_clock(monkeypatch):
    strat, books, start = _fast_bot(monkeypatch, 0.0)
    t = start + 60
    strat._now = lambda: t

    async def run():
        books.apply(_book("UP", 0.45, 0.48))
        strat.signals.move = 0.0
        await _turn(strat, t)                              # no move: no bid, the window exists
        window = strat._windows[("s1", "c")]
        assert window.resting == {}
        strat.signals.move = 1.0
        strat.record_crypto_price(_spot(t + 0.02))         # the step starts on the update itself
        await asyncio.gather(*[x for x in asyncio.all_tasks() if x is not asyncio.current_task()])
        return {k: p.price for k, p in window.resting.items()}

    assert asyncio.run(run()) == {"U": 0.46}


# --- feed setting: Binance or Coinbase spot for the trigger -----------------------------------------------------

from _workers.services.strategies.lab.signals import Signals  # noqa: E402
from _workers.services.streams.crypto_price_stream_service import CryptoPriceStreamService  # noqa: E402


def test_feed_is_a_setting_of_signalbid_only():
    assert rules.resolve("signalbid", {"feed": 1})[2].feed == "coinbase"
    assert rules.resolve("signalbid", {})[2].feed == "binance"
    assert rules.resolve("spot10", {"feed": 1})[2].feed == "binance"


def test_the_coinbase_ticks_are_their_own_series_and_the_view_reads_its_feed():
    sig = Signals()
    for t, binance, coinbase in ((100.0, 60000.0, 60010.0), (101.0, 60000.0, 60016.0)):
        sig.record("btc", {"stream": "spot", "value": binance, "received_timestamp": t * 1000})
        sig.record("btc", {"stream": "coinbase_spot", "value": coinbase, "received_timestamp": t * 1000})
    assert sig.move_bp("btc", 101.0, 1.0) == 0.0
    view = rules.View(signals=sig, coin="btc", start=0, end=300, now=101.0, up_bid=0.5, up_ask=0.52,
                      feed="coinbase")
    assert round(view.move(1.0), 3) == round((60016 / 60010 - 1) * 1e4, 3)


def test_a_coinbase_update_runs_the_fast_step_of_a_coinbase_bot_and_a_binance_update_does_not(monkeypatch):
    strat, books, start = _fast_bot(monkeypatch, 0.0, feed=1)
    t = start + 60
    strat._now = lambda: t

    async def run():
        books.apply(_book("UP", 0.45, 0.48))
        strat.signals.move = 0.0
        await _turn(strat, t)
        window = strat._windows[("s1", "c")]
        assert window.maker.feed == "coinbase"
        strat.signals.move = 1.0
        strat.record_crypto_price(_spot(t + 0.02))         # Binance: not this bot's feed
        assert not window.busy
        strat.record_crypto_price({**_spot(t + 0.03), "stream": "coinbase_spot", "source": "coinbase"})
        await asyncio.gather(*[x for x in asyncio.all_tasks() if x is not asyncio.current_task()])
        return {k: p.price for k, p in window.resting.items()}

    assert asyncio.run(run()) == {"U": 0.46}


def test_a_coinbase_match_becomes_a_coinbase_spot_update():
    service = CryptoPriceStreamService(["btcusdt", "bnbusdt"], include_binance=False, coinbase_direct=True)
    products = service._coinbase_symbols()
    assert products == {"BTC-USD": "btcusdt"}               # Coinbase lists no BNB
    msg = {"type": "match", "product_id": "BTC-USD", "price": "77465.29", "time": "2026-10-31T16:27:54.525183Z"}
    update = service._normalize_coinbase_trade(msg, 1793464074600, products)
    assert update["stream"] == "coinbase_spot" and update["symbol"] == "btcusdt" and update["value"] == 77465.29
    assert update["timestamp"] == 1793464074525 and update["received_timestamp"] == 1793464074600
    assert service._normalize_coinbase_trade({**msg, "type": "last_match"}, 0, products) is None


def test_the_replay_refuses_the_coinbase_feed():
    import pytest
    with pytest.raises(ValueError):
        spot10_replay.Spot10Replay({"feed": 1}, strategy_id="signalbid")


# --- variant 4: the perp feed, the trigger settings and the Polymarket imbalance gate ----------------------------

def test_move_s_and_move_bp_set_the_trigger():
    sig = _signals(move=0.2)
    lookbacks = []
    sig.move_bp = lambda coin, t, lookback: lookbacks.append(lookback) or sig.move
    assert rules._signalbid(_view(sig, 0.45, 0.48)) == {}
    params = {"move_s": 0.5, "move_bp": 0.16}
    assert rules._signalbid(_view(sig, 0.45, 0.48, params=params)) == {"U": (0.46, 5.0)}
    assert lookbacks == [1.0, 0.5]
    sig.move = -0.16
    assert rules._signalbid(_view(sig, 0.45, 0.48, params=params)) == {"D": (0.53, 5.0)}


def test_imb_min_blocks_and_cancels_a_bid_on_a_side_whose_own_book_leans_against_it():
    sig, params = _signals(move=0.5), {"imb_min": -0.6}
    # Up touch 10 bid against 90 ask: Up imbalance -0.8, Down +0.8.
    assert rules._signalbid(_view(sig, 0.45, 0.48, up_bid_size=10.0, up_ask_size=90.0, params=params)) == {}
    sig.move = -0.5
    assert rules._signalbid(_view(sig, 0.45, 0.48, up_bid_size=10.0, up_ask_size=90.0, params=params)) \
        == {"D": (0.53, 5.0)}
    sig.move, state = 0.5, {}
    assert rules._signalbid(_view(sig, 0.45, 0.48, up_bid_size=50.0, up_ask_size=50.0, params=params,
                                  state=state)) == {"U": (0.46, 5.0)}
    sig.move = 0.0
    assert rules._signalbid(_view(sig, 0.46, 0.48, now=100.5, up_bid_size=10.0, up_ask_size=90.0, params=params,
                                  state=state)) == {}                    # the book turned: cancel
    # Unknown sizes, or the gate at -1, do not block.
    sig.move = 0.5
    assert rules._signalbid(_view(sig, 0.45, 0.48, params=params)) == {"U": (0.46, 5.0)}
    assert rules._signalbid(_view(sig, 0.45, 0.48, up_bid_size=10.0, up_ask_size=90.0,
                                  params={"imb_min": -1})) == {"U": (0.46, 5.0)}


def test_imb_min_gives_the_rule_the_sizes_input_and_feed_2_is_the_perp():
    assert "sizes" in rules.resolve("signalbid", {"imb_min": -0.6})[2].inputs
    assert not rules.resolve("signalbid", {"imb_min": -1})[2].inputs
    assert not rules.resolve("signalbid", {})[2].inputs
    assert rules.resolve("signalbid", {"feed": 2})[2].feed == "perp"


def test_the_perp_ticks_are_their_own_series():
    sig = Signals()
    for t, spot, perp in ((100.0, 60000.0, 59980.0), (101.0, 60000.0, 59986.0)):
        sig.record("btc", {"stream": "spot", "value": spot, "received_timestamp": t * 1000})
        sig.record("btc", {"stream": "perp_spot", "value": perp, "received_timestamp": t * 1000})
    view = rules.View(signals=sig, coin="btc", start=0, end=300, now=101.0, up_bid=0.5, up_ask=0.52, feed="perp")
    assert sig.move_bp("btc", 101.0, 1.0) == 0.0
    assert round(view.move(1.0), 3) == round((59986 / 59980 - 1) * 1e4, 3)


def test_a_perp_update_runs_the_fast_step_of_a_perp_bot(monkeypatch):
    strat, books, start = _fast_bot(monkeypatch, 0.0, feed=2)
    t = start + 60
    strat._now = lambda: t

    async def run():
        books.apply(_book("UP", 0.45, 0.48))
        strat.signals.move = 0.0
        await _turn(strat, t)
        window = strat._windows[("s1", "c")]
        assert window.maker.feed == "perp"
        strat.signals.move = 1.0
        strat.record_crypto_price(_spot(t + 0.02))         # Binance spot: not this bot's feed
        assert not window.busy
        strat.record_crypto_price({**_spot(t + 0.03), "stream": "perp_spot", "source": "binance_perp"})
        await asyncio.gather(*[x for x in asyncio.all_tasks() if x is not asyncio.current_task()])
        return {k: p.price for k, p in window.resting.items()}

    assert asyncio.run(run()) == {"U": 0.46}


def test_a_futures_market_trade_becomes_a_perp_spot_update():
    service = CryptoPriceStreamService(["btcusdt"], include_binance=False, perp_direct=True)
    msg = {"e": "trade", "E": 1793464074530, "s": "BTCUSDT", "p": "77440.10", "q": "0.010", "X": "MARKET",
           "T": 1793464074525, "m": False}
    update = service._normalize_perp_trade(msg, 1793464074600)
    assert update["stream"] == "perp_spot" and update["symbol"] == "btcusdt" and update["value"] == 77440.10
    assert update["timestamp"] == 1793464074525 and update["received_timestamp"] == 1793464074600
    assert service._normalize_perp_trade({**msg, "e": "aggTrade"}, 0) is None
    assert service._normalize_perp_trade({**msg, "X": "INSURANCE_FUND"}, 0) is None


def test_the_catalog_takes_the_variant_4_settings():
    from backtesting.infra.strategy_catalog import normalize_parameters
    p = normalize_parameters("signalbid", {"fast": 1, "feed": 2, "move_s": 0.5, "move_bp": 0.16, "imb_min": -0.6})
    assert (p["feed"], p["move_s"], p["move_bp"], p["imb_min"]) == (2, 0.5, 0.16, -0.6)
    d = normalize_parameters("signalbid", {})
    assert (d["move_s"], d["move_bp"], d["imb_min"]) == (1.0, 0.3, -1)


def test_hold_s_sets_how_long_the_bid_rests_after_the_last_trigger():
    from backtesting.infra.strategy_catalog import normalize_parameters
    sig, state = _signals(move=3.0), {}
    params = {"hold_s": 30.0, "move_bp": 2.7}
    assert rules._signalbid(_view(sig, 0.45, 0.48, state=state, params=params)) == {"U": (0.46, 5.0)}
    sig.move = 0.1
    assert rules._signalbid(_view(sig, 0.46, 0.48, now=129.9, state=state, params=params)) == {"U": (0.46, 5.0)}
    assert rules._signalbid(_view(sig, 0.46, 0.48, now=130.0, state=state, params=params)) == {}
    assert normalize_parameters("signalbid", {})["hold_s"] == 2.0
    assert normalize_parameters("signalbid", {"hold_s": 30})["hold_s"] == 30.0


def test_signalbid_runs_live_as_a_probe():
    from _workers.services.strategies.lab_strategy import LIVE_MAKER_RULES, LIVE_RULES
    assert "signalbid" in LIVE_MAKER_RULES and "signalbid" in LIVE_RULES


def test_cancel_bp_cancels_on_a_smaller_move_against_the_side():
    from backtesting.infra.strategy_catalog import normalize_parameters
    params = {"move_bp": 2.7, "hold_s": 30.0, "cancel_bp": 1.0}
    sig, state = _signals(move=3.0), {}
    assert rules._signalbid(_view(sig, 0.45, 0.48, state=state, params=params)) == {"U": (0.46, 5.0)}
    sig.move = -0.9
    assert rules._signalbid(_view(sig, 0.46, 0.48, now=101.0, state=state, params=params)) == {"U": (0.46, 5.0)}
    sig.move = -1.0
    assert rules._signalbid(_view(sig, 0.46, 0.48, now=101.1, state=state, params=params)) == {}
    sig, state = _signals(move=3.0), {}                     # no cancel_bp: the trigger size cancels (as before)
    p2 = {"move_bp": 2.7, "hold_s": 30.0, "cancel_bp": None}
    assert rules._signalbid(_view(sig, 0.45, 0.48, state=state, params=p2)) == {"U": (0.46, 5.0)}
    sig.move = -1.0
    assert rules._signalbid(_view(sig, 0.46, 0.48, now=101.0, state=state, params=p2)) == {"U": (0.46, 5.0)}
    assert normalize_parameters("signalbid", {})["cancel_bp"] is None
    assert normalize_parameters("signalbid", {"cancel_bp": 1.0})["cancel_bp"] == 1.0


def test_live_signalbid_windows_step_on_the_feed_update_and_other_live_rules_do_not():
    from types import SimpleNamespace
    from _workers.services.strategies.lab_strategy import LIVE_FAST_RULES, LabStrategy
    fast = SimpleNamespace(fast=True, feed="binance")

    def window(rule, live, **kw):
        base = dict(maker=fast, coin="btc", done=False, busy=False, live=live, rule=rule, begin=0.0, stop=100.0)
        base.update(kw)
        return SimpleNamespace(**base)

    assert "signalbid" in LIVE_FAST_RULES
    pick = LabStrategy._fast_window
    assert pick(window("signalbid", True), "btc", "binance", 50.0)
    assert pick(window("signalbid", False), "btc", "binance", 50.0)
    assert pick(window("otherfast", False), "btc", "binance", 50.0)
    assert not pick(window("otherfast", True), "btc", "binance", 50.0)        # other live fast rules: clock only
    assert not pick(window("signalbid", True, busy=True), "btc", "binance", 50.0)
    assert not pick(window("signalbid", True), "eth", "binance", 50.0)
    assert not pick(window("signalbid", True), "btc", "bn_perp", 50.0)
    assert not pick(window("signalbid", True), "btc", "binance", 100.0)
