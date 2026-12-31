"""Speed fixes of the BTC move maker (research/signal-maker README section 9, 2026-11-15).

1. Trigger (setting trigger_mode 1, variant V10): each Binance trade is a decision; the first trade whose price is
   move_bp or more from the minimum (Up) or maximum (Down) of the trades of the move_s before it fires, on that trade.
2. Post path: the step starts in the feed handler and sends before any other work; the risk gates read memory only.
Both apply to the live bot and its paper twin alike."""
import asyncio
import random
import time

import pytest

from _core.trading import fill_model
from _workers.services.execution import order_event_log as event_log_module
from _workers.services.strategies.lab import maker_delays, rules
from _workers.services.strategies.lab.signals import Signals
from _workers.services.strategies.lab.tests.test_lab import _book, _setup, _turn
from _workers.services.strategies.lab_strategy import LabStrategy

SETTINGS = {"move_bp": 2.7, "move_s": 1.0, "hold_s": 30.0, "cancel_bp": 1.0, "max_fills": 1,
            "min_bid_cents": 10, "max_bid_cents": 90, "trigger_mode": 1}
BASE = 60000.0


def _px(bp: float) -> float:
    return BASE * (1 + bp / 1e4)


def _tick(t: float, bp: float, trade_lag_ms: float = 117.0) -> dict:
    return {"symbol": "btcusdt", "stream": "spot", "source": "binance", "value": _px(bp),
            "timestamp": int(t * 1000 - trade_lag_ms), "received_timestamp": t * 1000,
            "received_perf": time.perf_counter()}


# --- 1. the trigger -------------------------------------------------------------------------------------------------

def test_the_crossing_trade_fires_and_the_old_window_trigger_fires_later():
    sig = Signals()
    path = [(100.0, 0.0), (100.3, -0.5), (100.6, 1.0), (100.8, 2.1), (100.9, 2.3), (101.0, 2.6), (101.2, 3.0)]
    for t, bp in path:
        sig.record("btc", _tick(t, bp))
    # 100.8: 2.1 + 0.5 = 2.6 bp over the minimum of the second before it (no); 100.9: 2.8 bp (the crossing trade).
    hits, newest = sig.extreme_crossings("btc", 99.0, 101.2, 1.0, 2.7)
    assert set(hits) == {"U"} and hits["U"][1] == 100.9 and newest == (101.2, 1)
    assert hits["U"][0] == pytest.approx((_px(2.3) / _px(-0.5) - 1) * 1e4)
    # The old trigger (latest price over the price 1 s before) crosses only at 101.2.
    assert sig.move_bp("btc", 101.0, 1.0) < 2.7 <= sig.move_bp("btc", 101.2, 1.0)
    # A scan after the crossing (cursor: 1 tick read at 100.9) sees only the newer trades.
    later, _ = sig.extreme_crossings("btc", 100.9, 101.2, 1.0, 2.7, 1)
    assert later["U"][1] == 101.0


def test_the_reference_set_is_the_trades_of_the_previous_move_s_only():
    sig = Signals()
    for t, bp in [(100.0, -3.0), (101.05, 0.0), (101.5, 0.1)]:
        sig.record("btc", _tick(t, bp))
    hits, _ = sig.extreme_crossings("btc", 101.0, 101.5, 1.0, 2.7)
    assert hits == {}                                      # the -3 bp trade is 1.05 s old at 101.05: not in the set
    sig.record("btc", _tick(101.6, -2.7))
    hits, _ = sig.extreme_crossings("btc", 101.5, 101.6, 1.0, 2.7)
    assert set(hits) == {"D"} and hits["D"][1] == 101.6   # 2.8 bp under the 0.1 bp maximum


def _view(sig, now, state, params=SETTINGS, up=(0.45, 0.48)):
    return rules.View(signals=sig, coin="btc", start=0, end=300, now=now, up_bid=up[0], up_ask=up[1],
                      state=state, params=dict(params))


def test_the_rule_fires_on_the_crossing_trade_with_the_same_side_price_and_hold():
    sig, state = Signals(), {}
    for t, bp in [(99.0, 0.0), (100.0, 0.0), (100.4, 1.0)]:
        sig.record("btc", _tick(t, bp))
    assert rules._signalbid(_view(sig, 100.4, state)) == {}
    sig.record("btc", _tick(100.5, 2.8))                   # 2.8 bp over the 0.0 minimum: fires now
    assert rules._signalbid(_view(sig, 100.5, state)) == {"U": (0.46, 5.0)}
    assert state["held"]["U"] == (0.46, 100.5 + 30.0)     # the hold counts from the crossing trade
    # The old trigger (mode 0) on the same ticks: the same side, price and hold when its window move crosses.
    old_state = {}
    assert rules._signalbid(_view(sig, 100.5, old_state, params=dict(SETTINGS, trigger_mode=0))) == {"U": (0.46, 5.0)}
    assert old_state["held"]["U"] == state["held"]["U"]
    # Down: a trade 2.7 bp or more under the maximum of the second before it.
    sig2, st2 = Signals(), {}
    for t, bp in [(200.0, 0.0), (200.2, 1.0), (200.5, -1.8)]:
        sig2.record("btc", _tick(t, bp))
    assert rules._signalbid(_view(sig2, 200.5, st2)) == {"D": (0.53, 5.0)}


def test_a_busy_step_does_not_lose_the_crossing_trade_and_keeps_its_time():
    sig, state = Signals(), {}
    sig.record("btc", _tick(100.0, 0.0))
    assert rules._signalbid(_view(sig, 100.0, state)) == {}
    sig.record("btc", _tick(100.3, 2.9))                   # crosses while the window is busy (no step)
    sig.record("btc", _tick(100.6, 1.5))                   # under the trigger at the next step
    assert rules._signalbid(_view(sig, 100.6, state)) == {"U": (0.46, 5.0)}
    assert state["held"]["U"][1] == 100.3 + 30.0
    assert state["trig_seen"] == (100.6, 1)
    assert rules._signalbid(_view(sig, 100.7, state)) == {"U": (0.46, 5.0)}   # held, no new trigger


def test_a_crossing_trade_in_the_same_receive_ms_as_the_last_step_is_still_a_decision():
    # Receive times have 1 ms resolution: 2 trades of one socket read share a ms. The step of the first trade must
    # not hide the second one, and the timing line must read the stamps of the crossing trade, not of its neighbour.
    sig, state = Signals(), {}
    sig.record("btc", _tick(100.0, 0.0))
    sig.record("btc", _tick(100.5, 1.0, trade_lag_ms=130.0))
    assert rules._signalbid(_view(sig, 100.5, state)) == {}
    assert state["trig_seen"] == (100.5, 1)
    sig.record("btc", _tick(100.5, 2.8, trade_lag_ms=120.0))   # the same receive ms, 2.8 bp over the minimum
    assert rules._signalbid(_view(sig, 100.5, state)) == {"U": (0.46, 5.0)}
    hit = state["trig_last"]["U"]
    assert hit[1] == 100.5 and hit[2] == 1 and state["trig_seen"] == (100.5, 2)
    assert sig.tick_stamps("btc", 100.5, hit[2])[0] == int(100.5 * 1000 - 120.0)
    assert sig.tick_stamps("btc", 100.5, 0)[0] == int(100.5 * 1000 - 130.0)
    assert sig.tick_stamps("btc", 100.5, 2) is None


def test_the_hold_counts_from_the_last_crossing_trade_of_a_busy_step():
    sig, state = Signals(), {}
    sig.record("btc", _tick(100.0, 0.0))
    assert rules._signalbid(_view(sig, 100.0, state)) == {}
    sig.record("btc", _tick(100.2, 2.8))                       # first crossing
    sig.record("btc", _tick(100.4, 3.5))                       # still 2.7 bp or more over the minimum
    assert rules._signalbid(_view(sig, 100.5, state)) == {"U": (0.46, 5.0)}
    assert state["trig_last"]["U"][1] == 100.2                 # the fire time of the timing line
    assert state["held"]["U"][1] == 100.4 + 30.0               # the hold: from the last trigger


def test_a_trigger_of_the_other_side_cancels_the_bid():
    sig, state = Signals(), {}
    params = dict(SETTINGS, cancel_bp=50.0)                # the window-move cancel out of the way
    sig.record("btc", _tick(100.0, 0.0))
    sig.record("btc", _tick(100.2, 2.8))
    assert rules._signalbid(_view(sig, 100.2, state, params)) == {"U": (0.46, 5.0)}
    sig.record("btc", _tick(100.5, 0.0))                   # 2.8 bp under the maximum: a Down trigger
    assert rules._signalbid(_view(sig, 100.5, state, params)) == {"D": (0.53, 5.0)}


def test_trigger_mode_is_a_catalog_setting_with_the_old_trigger_as_default():
    from backtesting.infra.strategy_catalog import normalize_parameters
    assert normalize_parameters("signalbid", {})["trigger_mode"] == 0
    assert normalize_parameters("signalbid", {"trigger_mode": 1})["trigger_mode"] == 1


# --- 2. the post path, live and twin --------------------------------------------------------------------------------

class _Client:
    """A live CLOB client stand-in: signs and posts at once, answers with an order id."""

    def __init__(self):
        self.posts = []

    def sign_post_only_buy(self, asset_id, price, size, expiration):
        return {"asset_id": asset_id, "price": price, "size": size}

    def order_hash(self, signed):
        return "0xhash"

    def post_order(self, signed, http_timings=None):
        self.posts.append(signed)
        return {"orderID": f"live-{len(self.posts)}", "success": True, "status": "live"}


def _bot(monkeypatch, live, delay=0.0, **settings):
    strat, books, executor, _, _, start, end = _setup("btc_lab_signalbid_5m", live=live)
    for rows in strat.monitor_service.active_orders["c"].values():
        rows[0]["updown_parameters"] = dict(SETTINGS, **settings)
    strat.signals = Signals()
    monkeypatch.setattr(strat, "PAPER_ORDER_DELAYS", True)
    monkeypatch.setattr(maker_delays, "post_s", lambda rng=None, move_bp=None, rule=None: delay)
    monkeypatch.setattr(maker_delays, "cancel_s", lambda rng=None, move_bp=None, rule=None: delay)
    client = _Client()
    db_reads = []

    async def order_is_paper(order):
        db_reads.append("mode")                            # the normal path: a DB read before the send
        return order.get("live_trading") is False

    async def stop_loss_hit(order, mode, stake=None):
        db_reads.append("stop")
        return None

    async def authenticated(user_id):
        return client

    async def tick_size(token_id, c, force_refresh=False):
        return 0.01

    async def matched(order, key):
        return 0.0

    monkeypatch.setattr(executor, "_order_is_paper", order_is_paper)
    monkeypatch.setattr(executor, "_stop_loss_hit", stop_loss_hit)
    monkeypatch.setattr(executor, "_get_authenticated_client", authenticated)
    monkeypatch.setattr(executor, "_get_tick_size", tick_size)
    monkeypatch.setattr(executor, "_track_live_resting", lambda order, key, expiration: None)
    if live:
        monkeypatch.setattr(executor, "resting_order_matched", matched)
    # A fresh in-memory copy of the bot's mode row and stop view (what warm_gate keeps); no refresh in the test.
    executor._gate["s1"] = {"at": time.monotonic() + 3600, "mode": {"live_trading": live, "is_active": True},
                            "view": None, "busy": False}
    lines = []
    monkeypatch.setattr(event_log_module.order_event_log, "emit",
                        lambda event, mode=None, **fields: lines.append((event, mode, fields)))
    return strat, books, executor, client, db_reads, lines, start


def _run_ticks(strat, books, start, ticks):
    t0 = start + 60

    async def run():
        books.apply(_book("UP", 0.45, 0.48))
        strat._now = lambda: t0
        await _turn(strat, t0)                             # the window exists; no move yet
        window = strat._windows[("s1", "c")]
        for dt, bp in ticks:
            strat._now = lambda dt=dt: t0 + dt
            strat.record_crypto_price(_tick(t0 + dt, bp))
            await asyncio.gather(*[x for x in asyncio.all_tasks() if x is not asyncio.current_task()])
        return window

    return asyncio.run(run()), t0


TICKS = [(0.1, 0.0), (0.4, 1.0), (0.6, 2.8), (0.8, 3.5)]   # crosses at +0.6 s (2.8 bp over the 0.0 minimum)


def test_the_live_post_is_sent_inside_the_feed_handler_of_the_crossing_trade_with_no_db_read(monkeypatch):
    strat, books, executor, client, db_reads, lines, start = _bot(monkeypatch, live=True)
    sent_in_handler = []
    original = strat.record_crypto_price

    def record(update):
        before = len(client.posts)
        original(update)
        sent_in_handler.append(len(client.posts) > before or bool(executor._resting_posts))

    strat.record_crypto_price = record
    window, t0 = _run_ticks(strat, books, start, TICKS)
    assert len(client.posts) == 1 and client.posts[0]["price"] == 0.46
    assert sent_in_handler == [False, False, True, False]  # the post left in the handler of the crossing trade
    assert db_reads == []                                  # pause and stop read the copy in memory
    post = [f for e, m, f in lines if e == "signal_post"]
    assert len(post) == 1 and post[0]["placed"] and post[0]["step"] == "feed"
    p = post[0]
    assert p["trigger_rcv_ms"] == pytest.approx((t0 + 0.6) * 1000)
    assert p["trade_ms"] == int((t0 + 0.6) * 1000 - 117)
    for key in ("rcv_us", "decision_us", "send_start_us", "send_end_us", "ack_us"):
        assert isinstance(p[key], int)
    assert p["rcv_us"] <= p["decision_us"] <= p["send_start_us"] <= p["send_end_us"] <= p["ack_us"]
    assert [e for e, m, f in lines if e in ("send", "ack")] == ["send", "ack"]


def test_the_twin_uses_the_same_trigger_and_logs_the_stamps_up_to_the_send_start(monkeypatch):
    live_strat, books, _, client, _, live_lines, start = _bot(monkeypatch, live=True)
    _run_ticks(live_strat, books, start, TICKS)
    twin, books2, _, _, db_reads, lines, start2 = _bot(monkeypatch, live=False)
    window, t0 = _run_ticks(twin, books2, start2, TICKS)
    assert {k: p.price for k, p in window.resting.items()} == {"U": 0.46}
    live_post = [f for e, m, f in live_lines if e == "signal_post"][0]
    twin_post = [f for e, m, f in lines if e == "signal_post" and m == "paper"][0]
    for key in ("tok", "price", "trigger_rcv_ms", "trigger_bp", "trade_ms", "step"):
        assert twin_post[key] == live_post[key]
    assert {"rcv_us", "decision_us", "send_start_us"} <= set(twin_post)
    assert "ack_us" not in twin_post and twin_post["fm"] == fill_model.VERSION
    assert db_reads == []


def test_the_twin_draws_the_fast_post_table():
    from _core.trading import fill_model
    assert fill_model.twin_path("signalbid") == "signalbid/fast_post"
    rng = random.Random(1)
    draws = sorted(maker_delays.post_s(rng, rule="signalbid") for _ in range(2000))
    assert 0.08 < draws[1000] < 0.14


@pytest.mark.parametrize("gate", ["market_cap", "day_cap"])
def test_the_caps_refuse_before_any_send(monkeypatch, gate):
    strat, books, executor, client, db_reads, lines, start = _bot(monkeypatch, live=True)
    if gate == "market_cap":
        monkeypatch.setattr(LabStrategy, "_market_refused", lambda self, window, tok, usd: True)
    else:
        monkeypatch.setattr(LabStrategy, "_day_capped", lambda self, window: True)
    _run_ticks(strat, books, start, TICKS)
    assert client.posts == [] and db_reads == []
    assert not [e for e, m, f in lines if e in ("send", "signal_post")]


def test_a_pause_refuses_before_any_send(monkeypatch):
    strat, books, executor, client, db_reads, lines, start = _bot(monkeypatch, live=True)
    executor._gate["s1"]["mode"] = {"live_trading": True, "is_active": False}       # paused in the copy

    async def deactivated(order):
        db_reads.append("mode")
        raise ValueError("Strategy s1 is deactivated: live order not sent")

    monkeypatch.setattr(executor, "_order_is_paper", deactivated)
    _run_ticks(strat, books, start, TICKS)
    assert client.posts == []
    assert db_reads and set(db_reads) == {"mode"}          # the pause takes the normal path, which refuses
    assert not [e for e, m, f in lines if e == "send"]


def test_a_stale_copy_or_a_stop_takes_the_normal_path(monkeypatch):
    strat, books, executor, client, db_reads, lines, start = _bot(monkeypatch, live=True)
    order = strat.monitor_service.active_orders["c"]["UP"][0]
    entry = executor._gate["s1"]
    assert executor._fast_gate(order, None) is False       # fresh, live, active: the post may go
    entry["at"] = time.monotonic() - executor.GATE_MAX_AGE_S - 0.1
    assert executor._fast_gate(order, None) is None        # stale
    entry["at"] = time.monotonic()
    entry["view"] = {"is_active": True, "stop_loss": 10.0, "strat_pnl": -10.0, "positions": []}
    assert executor._fast_gate(order, None) is None        # at the stop: the normal path stops the bot
    entry["view"] = {"is_active": True, "stop_loss": 10.0, "strat_pnl": -2.0, "positions": []}
    assert executor._fast_gate(order, None) is False
    entry["view"] = {"is_active": False}
    assert executor._fast_gate(order, None) is None
    entry["mode"], entry["view"] = None, None
    assert executor._fast_gate(order, None) is None        # no mode row read yet


def test_a_stop_hit_in_the_normal_path_sends_nothing(monkeypatch):
    strat, books, executor, client, db_reads, lines, start = _bot(monkeypatch, live=True)
    executor._gate["s1"]["view"] = {"is_active": True, "stop_loss": 10.0, "strat_pnl": -11.0, "positions": []}

    async def stopped(order, mode, stake=None):
        db_reads.append("stop")
        return {"error": "stop loss reached"}

    monkeypatch.setattr(executor, "_stop_loss_hit", stopped)
    _run_ticks(strat, books, start, TICKS)
    assert client.posts == [] and "stop" in db_reads
