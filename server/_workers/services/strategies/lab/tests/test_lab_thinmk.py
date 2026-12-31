"""thinmk (strategy-lab/mechanism_copy_thin5m_open.md section 6, probe v1): the thin-coin 5m maker probe. 5-share
bids at the other makers' best bid when the TWAP fair value (Binance lead) covers it by 1c, in the first 180 s of the
DOGE, BNB and HYPE 5m windows; cancel on a fair move; feed guards; one fill per token; the order-log lines."""
import asyncio
import time
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from _workers.services.execution import order_event_log as oel
from _workers.services.execution.order_execution_service import OrderExecutionService
from _workers.services.streams.order_book_state import OrderBookState
from _workers.services.strategies.lab import rules
from _workers.services.strategies.lab import thin_maker as tm
from _workers.services.strategies.lab.signals import Signals
from _workers.services.strategies.lab.tests.test_lab import _book, _chainlink, _turn
from _workers.services.strategies.lab_strategy import (
    LIVE_MAKER_RULES, PAPER_CANCELS_AHEAD_RULES, QUOTE_LOG_RULES, RECOVER_RULES, LabStrategy)

START = int(datetime(2026, 11, 11, 15, 0, tzinfo=timezone.utc).timestamp())   # before the wall clock (fill times)
END = START + 300
SLUG = f"doge-updown-5m-{START}"
P = 0.06


def _cl_price(s):
    """Chainlink spot: alternates P and P(1 + 2 bp) each 10 s up to start - 60 s (a known volatility), then flat."""
    if s >= START - 60:
        return P
    return P * (1.0002 if (s // 10) % 2 else 1.0)


def _signals(until, binance=P, coin="doge"):
    """Chainlink spot and TWAP60 (= P) to `until`, and Binance spot ticks every 0.5 s from start - 20 s: P, then
    `binance` in the last 1.5 s (after the last Chainlink report, so the Binance lead moves the fair value)."""
    sig = Signals()
    _chainlink(sig, coin, range(START - 400, int(until)), _cl_price, twap=lambda s: P)
    _binance(sig, coin, START - 20, until, lambda t: binance if t >= until - 1.5 else P)
    return sig


def _binance(sig, coin, t0, t1, price):
    t = t0
    while t < t1:
        sig.record(coin, {"stream": "spot", "value": price(t) if callable(price) else price,
                          "received_timestamp": int(t * 1000)})
        t += 0.5


def _books(up_bid, up_ask, bid_size=10.0, ask_size=10.0, more_bids=()):
    books = OrderBookState()
    books.link_pair("UP", "DN")
    bids = ([] if up_bid is None else [(up_bid, bid_size)]) + list(more_bids)
    books.apply({"event_type": "book", "asset_id": "UP",
                 "bids": [{"price": str(p), "size": str(z)} for p, z in bids],
                 "asks": [] if up_ask is None else [{"price": str(up_ask), "size": str(ask_size)}]})
    return books


def _view(sig, now, up_bid=0.48, up_ask=0.51, state=None, filled=None, params=None, books=None, coin="doge",
          start=START, end=END, paid=None):
    return rules.View(signals=sig, coin=coin, start=start, end=end, now=now, up_bid=up_bid, up_ask=up_ask,
                      state={} if state is None else state,
                      filled={"U": 0.0, "D": 0.0} if filled is None else filled, params=params or {},
                      paid={"U": None, "D": None} if paid is None else paid,
                      books=books if books is not None else _books(up_bid, up_ask), tokens=("UP", "DN"))


# --- the rule -------------------------------------------------------------------------------------------------


def test_fair_is_one_half_on_a_flat_price_and_moves_with_binance():
    now = START + 30.2
    assert tm.fair_up(_signals(now), "doge", START, END, now) == pytest.approx(0.5)
    up = tm.fair_up(_signals(now, binance=P * 1.0003), "doge", START, END, now)
    down = tm.fair_up(_signals(now, binance=P * 0.9997), "doge", START, END, now)
    assert up > 0.55 and down < 0.45


def test_bids_at_the_others_best_bid_only_where_fair_covers_it_by_1c():
    now = START + 30.2
    st = {}
    # Fair 0.5: Up best bid 0.48 (2c under), Down best bid 0.49 (1c under): both quoted at the touch.
    assert tm.quote(_view(_signals(now), now, state=st)) == {"U": (0.48, 5.0), "D": (0.49, 5.0)}
    assert st["gold"]["fair_up"] == pytest.approx(0.5) and st["gold"]["why"] is None
    # Binance up 3 bp: F_up over 0.55, F_down under 0.45: only the Up bid (the side the move favours).
    st = {}
    assert tm.quote(_view(_signals(now, binance=P * 1.0003), now, state=st)) == {"U": (0.48, 5.0)}
    assert st["gold"]["side"]["D"] == "fair"
    # Down 3 bp: only the Down bid.
    st = {}
    assert tm.quote(_view(_signals(now, binance=P * 0.9997), now, state=st)) == {"D": (0.49, 5.0)}
    assert st["gold"]["side"]["U"] == "fair"
    # A 2c margin (setting) leaves only the Up bid at fair 0.5.
    assert tm.quote(_view(_signals(now), now, params={"margin_cents": 2})) == {"U": (0.48, 5.0)}


def test_never_above_or_under_the_touch_outside_20c_to_80c_or_at_the_ask():
    now = START + 30.2
    sig = _signals(now)
    st = {}
    assert tm.quote(_view(sig, now, up_bid=0.15, up_ask=0.17, state=st)) == {}
    assert st["gold"]["side"] == {"U": "band", "D": "band"}
    st = {}
    assert tm.quote(_view(sig, now, up_bid=None, up_ask=None, state=st)) == {}
    assert st["gold"]["side"] == {"U": "no_bid", "D": "no_bid"}
    # The bid is the other makers' best bid itself: a deeper level is not used when the touch fails the margin.
    books = _books(0.495, 0.51, more_bids=[(0.47, 30.0)])
    out = tm.quote(_view(sig, now, up_bid=0.495, up_ask=0.51, books=books))
    assert "U" not in out


def test_own_bid_is_taken_out_of_the_book_live_and_twin():
    now = START + 30.2
    sig = _signals(now)
    alone = _books(0.48, 0.51, bid_size=5.0, more_bids=[(0.47, 20.0)])      # only our 5 shares at 0.48
    for key in ("live_resting", "sibling_resting"):
        assert tm.quote(_view(sig, now, state={key: {"U": (0.48, 5.0)}}, books=alone))["U"] == (0.47, 5.0)
        shared = _books(0.48, 0.51, bid_size=12.0)
        assert tm.quote(_view(sig, now, state={key: {"U": (0.48, 5.0)}}, books=shared))["U"] == (0.48, 5.0)


def test_feed_guards_new_bids_need_fresh_feeds_and_old_feeds_pull_every_bid():
    now = START + 30.2
    sig = _signals(START + 27.6)            # Binance last at 27.5 (2.7 s), Chainlink received at 27 (3.2 s)
    st = {}
    assert tm.quote(_view(sig, now, state=st)) == {}
    assert st["gold"]["side"] == {"U": "feed_age", "D": "feed_age"} and st["feed_stats"]["stale"] == 1
    # A resting bid at the same touch stays while the feeds are 2 to 5 s old ...
    st = {"resting_px": {"U": 0.48}}
    assert tm.quote(_view(sig, now, state=st)) == {"U": (0.48, 5.0)}
    # ... but not when the touch moved.
    st = {"resting_px": {"U": 0.47}}
    assert tm.quote(_view(sig, now, state=st)) == {}
    # Over 5 s: no quotes at all.
    st = {"resting_px": {"U": 0.48}}
    assert tm.quote(_view(sig, START + 33.0, state=st)) == {} and st["gold"]["why"] == "feed"
    st = {}
    assert tm.quote(_view(Signals(), now, state=st)) == {} and st["gold"]["why"] == "warmup"


def test_one_fill_per_token_the_settle_hold_and_the_series():
    now = START + 30.2
    sig = _signals(now)
    st = {}
    assert tm.quote(_view(sig, now, state=st, filled={"U": 2.0, "D": 0.0}, paid={"U": 0.48, "D": None})) == \
        {"D": (0.49, 5.0)}
    assert st["gold"]["side"]["U"] == "filled"
    st = {"settle_hold": True}
    assert tm.quote(_view(sig, now, state=st)) == {} and st["gold"]["why"] == "settle_hold"
    st = {}
    assert tm.quote(_view(sig, now, state=st, end=START + 900)) == {} and st["gold"]["why"] == "series"
    st = {}
    assert tm.quote(_view(_signals(now, coin="btc"), now, state=st, coin="btc")) == {}
    assert st["gold"]["why"] == "series"


def test_pair_guard_blocks_the_second_token_when_the_pair_costs_over_99c_for_the_rest_of_the_window():
    """BNB 2026-11-14: Up filled 5 @0.59, then the fair value fell and Down filled 5 @0.67 (1.26 per 1.00 payout).
    v1.2 (note 6.3): after a fill, a bid b on the other token only if p_fill + b + fees <= 0.99 (maker fee 0)."""
    now = START + 30.2
    sig = _signals(now, binance=P * 0.999)          # F_up about 0.11: F_down covers a 0.67 bid by far
    filled, paid = {"U": 5.0, "D": 0.0}, {"U": 0.59, "D": None}
    st = {}
    # Without a fill, the 0.67 Down bid passes the fair check: the guard is the only block.
    assert tm.quote(_view(sig, now, up_bid=0.30, up_ask=0.33, state={})) == {"D": (0.67, 5.0)}
    assert tm.quote(_view(sig, now, up_bid=0.30, up_ask=0.33, state=st, filled=filled, paid=paid)) == {}
    assert st["gold"]["side"] == {"U": "filled", "D": "pair"} and st["pair_block"] == ["D"]
    assert st["gold"]["D"]["paid_other"] == 0.59
    # The latch: a later Down touch that would pass (0.59 + 0.30 = 0.89) still gets no bid in this window.
    assert tm.quote(_view(sig, now + 0.5, up_bid=0.68, up_ask=0.70, state=st, filled=filled, paid=paid)) == {}
    assert st["gold"]["side"]["D"] == "pair"
    # An unknown fill price blocks (fail closed).
    st = {}
    assert tm.quote(_view(sig, now, up_bid=0.68, up_ask=0.70, state=st, filled=filled)) == {}
    assert st["gold"]["side"]["D"] == "pair"
    assert tm.pair_cost(0.59, 0.67) == pytest.approx(1.26) and tm.PAIR_MAX == 0.99 and tm.MAKER_FEE == 0.0


def test_pair_guard_allows_a_cheap_second_token_and_the_99c_edge():
    now = START + 30.2
    sig = _signals(now, binance=P * 0.999)
    filled, paid = {"U": 5.0, "D": 0.0}, {"U": 0.59, "D": None}
    # Down touch 0.39 (Up ask 0.61): 0.59 + 0.39 = 0.98: allowed.
    st = {}
    assert tm.quote(_view(sig, now, up_bid=0.58, up_ask=0.61, state=st, filled=filled, paid=paid)) == \
        {"D": (0.39, 5.0)}
    assert "pair_block" not in st
    # Exactly 0.99 is allowed; 1.00 is not (a zero-profit pair).
    assert tm.quote(_view(sig, now, up_bid=0.58, up_ask=0.60, state={}, filled=filled, paid=paid)) == \
        {"D": (0.40, 5.0)}
    st = {}
    assert tm.quote(_view(sig, now, up_bid=0.58, up_ask=0.59, state=st, filled=filled, paid=paid)) == {}
    assert st["gold"]["side"]["D"] == "pair"
    # The setting: pair_max_cents 98 blocks the 0.99 pair.
    assert tm.quote(_view(sig, now, up_bid=0.58, up_ask=0.60, state={}, filled=filled, paid=paid,
                          params={"pair_max_cents": 98})) == {}
    # A Down fill guards the Up token the same way.
    sig_up = _signals(now, binance=P * 1.001)
    st = {}
    assert tm.quote(_view(sig_up, now, up_bid=0.62, up_ask=0.70, state=st, filled={"U": 0.0, "D": 5.0},
                          paid={"U": None, "D": 0.45})) == {}
    assert st["gold"]["side"] == {"U": "pair", "D": "filled"}
    assert tm.quote(_view(sig_up, now, up_bid=0.52, up_ask=0.70, state={}, filled={"U": 0.0, "D": 5.0},
                          paid={"U": None, "D": 0.45})) == {"U": (0.52, 5.0)}


def test_pair_guard_does_not_hold_a_resting_bid_that_breaks_the_pair():
    now = START + 30.2
    sig = _signals(now, binance=P * 0.999)
    filled, paid = {"U": 5.0, "D": 0.0}, {"U": 0.59, "D": None}
    # A Down bid rests at 0.41 (posted 0.2 s ago, inside the replace gap, under the 0.42 ask); the touch moves to
    # 0.39: no hold at 0.41 (0.59 + 0.41 = 1.00), the bid goes to the touch 0.39 (0.98).
    st = {"resting_px": {"D": 0.41}, "posted_at": {"D": now - 0.2}}
    assert tm.quote(_view(sig, now, up_bid=0.58, up_ask=0.61, state=dict(st))) == {"D": (0.41, 5.0)}   # no fill: held
    st = {"resting_px": {"D": 0.41}, "posted_at": {"D": now - 0.2}}
    assert tm.quote(_view(sig, now, up_bid=0.58, up_ask=0.61, state=st, filled=filled, paid=paid)) == \
        {"D": (0.39, 5.0)}
    assert st["gold"]["side"].get("D") != "hold"


def test_rule_registration_live_and_the_calibrated_paper_queue():
    base, taker, maker, _ = rules.resolve("thinmk")
    assert taker is None and maker.quote is tm.quote
    assert maker.begin(START, END) == START + 2 and maker.stop(START, END) == START + 180
    assert {"thinmk"} <= LIVE_MAKER_RULES & QUOTE_LOG_RULES & RECOVER_RULES
    assert "thinmk" not in PAPER_CANCELS_AHEAD_RULES                # the shared fill model (fill-calibration)
    assert rules.rule_name("hype_lab_thinmk_5m", "_lab_") == "thinmk"


# --- the strategy: paper twin, live, order log ----------------------------------------------------------------


def _setup(monkeypatch, live=False):
    books = OrderBookState()
    executor = OrderExecutionService()
    executor.set_order_books(books)
    booked, events = [], []

    async def handle_success(order_id, order, response, active_orders=None):
        booked.append((order_id, response))
        return {"success": True}

    executor._handle_successful_execution = handle_success
    executor.future_orders_service = SimpleNamespace(
        claim_paper_order=lambda order_id, require_unexpired=True: {"id": order_id},
        stop_loss_view=lambda strat_id: None,
        stop_strategy_with_resting=lambda strat_id: {"cancelled": ["u1", "d1"]},
    )
    executor._paper_fee_info = lambda token_id, condition_id: (0.07, 1.0)
    executor._schedule_markouts = lambda row, mode: None
    monkeypatch.setattr(oel.order_event_log, "emit", lambda event, mode=None, **row: events.append((event, mode, row)))
    monkeypatch.setattr(LabStrategy, "GOLD_MARKOUT_HORIZONS_S", ())

    def row(oid, outcome, token):
        return {"id": oid, "outcome": outcome, "token_id": token, "status": "started", "strat_id": "s1",
                "strat_name": "doge_lab_thinmk_5m", "order_size_usdc": 5.0, "live_trading": live,
                "market_slug": SLUG, "expires_at": datetime.fromtimestamp(END, timezone.utc)}

    monitor = SimpleNamespace(
        active_orders={"c": {"UP": [row("u1", "up", "UP")], "DN": [row("d1", "down", "DN")]}},
        websocket_service=SimpleNamespace(order_books=books), resting_order_executor=executor,
        _as_utc=lambda dt: dt, _handle_triggered_order=None)
    strat = LabStrategy(monitor)
    strat.PAPER_ORDER_DELAYS = False
    clock = [START]
    strat._now = lambda: clock[0]
    return strat, books, executor, booked, events, clock


def _feed(strat, t0, t1, binance=P):
    _chainlink(strat.signals, "doge", range(int(t0), int(t1)), _cl_price, twap=lambda s: P)
    _binance(strat.signals, "doge", max(t0, START - 20), t1, binance)


def test_paper_window_quotes_the_first_180s_pulls_on_a_fair_move_and_cancels_at_the_stop(monkeypatch):
    strat, books, executor, booked, events, clock = _setup(monkeypatch)
    _feed(strat, START - 400, START + 31)

    async def run():
        books.apply(_book("UP", 0.48, 0.51, bid_size=10.0, ask_size=10.0))
        clock[0] = START + 30.2
        await _turn(strat, START + 30.2)
        window = strat._windows[("s1", "c")]
        first = {t: p.price for t, p in window.resting.items()}
        cancels_ahead = {executor._paper_resting.orders[p.key].cancels for p in window.resting.values()}
        # Binance falls 3 bp: F_up under 0.49, so the Up bid at 0.48 is cancelled; the Down bid stays.
        _feed(strat, START + 31, START + 32, binance=P * 0.9997)
        clock[0] = START + 31.9
        await _turn(strat, START + 31.9)
        after_move = {t: p.price for t, p in window.resting.items()}
        _feed(strat, START + 32, START + 181, binance=P * 0.9997)
        clock[0] = START + 180
        await _turn(strat, START + 180)
        return window, first, cancels_ahead, after_move

    window, first, cancels_ahead, after_move = asyncio.run(run())
    assert first == {"U": 0.48, "D": 0.49} and cancels_ahead == {False}
    assert after_move == {"D": 0.49}
    assert window.done and window.resting == {}
    quotes = [row for event, mode, row in events if event == "quote"]
    assert {(q["tok"], q["price"], q["placed"]) for q in quotes} == {("U", 0.48, True), ("D", 0.49, True)}
    q = quotes[0]
    assert q["rule"] == "thinmk" and q["fair_up"] == pytest.approx(0.5) and q["ptb"] == pytest.approx(P)
    assert q["feed_age_ms"] < 1000 and q["chain_age_ms"] < 2000 and q["level_shown"] == 10.0
    reasons = [(row["tok"], row["reason"]) for event, mode, row in events if event == "unquote"]
    assert reasons == [("U", "fair"), ("D", "stop")]
    assert any(event == "thin_window" for event, _, _ in events)


def test_paper_fill_closes_the_token_and_writes_a_thin_fill_line(monkeypatch):
    strat, books, executor, booked, events, clock = _setup(monkeypatch)
    _feed(strat, START - 400, START + 31)

    async def run():
        books.apply(_book("UP", 0.48, 0.51, bid_size=10.0, ask_size=10.0))
        clock[0] = START + 30.2
        await _turn(strat, START + 30.2)
        window = strat._windows[("s1", "c")]
        executor.record_market_trade({"asset_id": "UP", "side": "SELL", "price": 0.47, "size": 50})  # through 0.48
        _feed(strat, START + 31, START + 32)
        for k in range(1, 6):
            clock[0] = START + 30.2 + 0.1 * k
            await _turn(strat, clock[0])
        return window

    window = asyncio.run(run())
    assert window.filled("U") == 5.0
    assert len([p for p in window.placements if p.tok == "U"]) == 1
    fills = [row for event, mode, row in events if event == "thin_fill"]
    assert len(fills) == 1 and fills[0]["tok"] == "U" and fills[0]["price"] == 0.48
    assert fills[0]["fair"] == pytest.approx(0.5) and fills[0]["edge_c"] == pytest.approx(2.0)
    assert not any(event.startswith("gold_") for event, _, _ in events)


class _LiveExecutor:
    def __init__(self):
        self.calls, self.matched, self.seq = [], {}, 0

    async def place_resting_order(self, row, price, shares, **kw):
        self.calls.append(("place", row["id"], price, shares))
        self.kw = kw
        self.seq += 1
        return f"live-{self.seq}"

    async def resting_order_matched(self, row, key):
        return self.matched.get(key, 0.0)

    async def cancel_resting_order(self, row, key):
        self.calls.append(("cancel", key))
        return self.matched.get(key, 0.0)

    async def record_resting_fills(self, order_id, row, fills, active_orders=None):
        self.calls.append(("book", order_id, tuple(fills)))
        return True


def test_live_window_places_with_the_stake_in_flight_and_a_gtd_from_the_stop(monkeypatch):
    strat, books, _, booked, events, clock = _setup(monkeypatch, live=True)
    executor = _LiveExecutor()
    strat.monitor_service.resting_order_executor = executor
    strat._gold_holds["s1"] = (START + 30.0, False)          # the settle hold was read: off
    monkeypatch.setattr(LabStrategy, "GOLD_MARKOUT_HORIZONS_S", (0,))
    _feed(strat, START - 400, START + 32)

    async def run():
        books.apply(_book("UP", 0.48, 0.51, bid_size=10.0, ask_size=10.0))
        clock[0] = START + 30.2
        await _turn(strat, START + 30.2)
        executor.matched["live-1"] = 5.0
        clock[0] = START + 31.0
        await _turn(strat, START + 31.0)
        return strat._windows[("s1", "c")]

    window = asyncio.run(run())
    places = [c for c in executor.calls if c[0] == "place"]
    assert ("place", "u1", 0.48, 5.0) in places and ("place", "d1", 0.49, 5.0) in places
    assert window.filled("U") == 5.0
    assert executor.kw.get("expires_s") == START + 180 and executor.kw.get("stake_in_flight") is True
    assert [row["tok"] for event, mode, row in events if event == "thin_fill"] == ["U"]
    marks = [row for event, mode, row in events if event == "thin_markout"]
    assert len(marks) == 1 and marks[0]["markout_c"] == pytest.approx(2.0)


def test_the_monitor_streams_hype():
    from _workers.orderbook_monitor_worker import OrderBookMonitorWorker
    assert {"dogeusdt", "bnbusdt", "hypeusdt"} <= set(OrderBookMonitorWorker.DEFAULT_CRYPTO_SYMBOLS)


def test_a_quiet_coin_price_on_a_live_stream_still_quotes():
    """v1.1: DOGE moves by 1.6 bp ticks, so its Binance price can stay still for seconds. The guard reads the age of
    the stream (any coin), not of the coin's last price change; after 5 s without a change the fair value has no
    Binance input and nothing is quoted."""
    now = START + 30.2
    sig = _signals(START + 27.4)                                    # DOGE: last change 2.8 s ago, Chainlink fresh
    _chainlink(sig, "doge", range(START + 27, START + 30), _cl_price, twap=lambda s: P)
    _binance(sig, "btc", START + 29, now, 90000.0)                  # the stream is alive
    st = {}
    assert tm.quote(_view(sig, now, state=st)) == {"U": (0.48, 5.0), "D": (0.49, 5.0)}
    assert st["gold"]["feed_age_ms"] < 500 and st["gold"]["px_age_ms"] == pytest.approx(3200.0)
    assert sig.stream_age_s(now) == pytest.approx(0.2) and sig.stream_age_s(now, "perp") == float("inf")
    _chainlink(sig, "doge", range(START + 30, START + 36), _cl_price, twap=lambda s: P)
    _binance(sig, "btc", now, START + 36, 90000.0)
    st = {}
    assert tm.quote(_view(sig, START + 35.6, state=st)) == {} and st["gold"]["why"] == "no_fair"


def test_no_quotes_until_300s_of_chainlink_reports_after_a_restart():
    now = START + 30.2
    sig = Signals()
    _chainlink(sig, "doge", range(START - 200, int(now)), _cl_price, twap=lambda s: P)   # 230 s of reports
    _binance(sig, "doge", START - 20, now, P)
    st = {}
    assert tm.quote(_view(sig, now, state=st)) == {} and st["gold"]["why"] == "warmup"
    assert sig.chain_span_s("doge", now) == pytest.approx(229.2) and sig.chain_span_s("bnb", now) == 0.0


# --- v1.2: the churn of the first live session (2026-11-14) ---------------------------------------------------


def test_a_touch_move_inside_the_replace_gap_holds_the_bid_while_fair_covers_it():
    now = START + 30.2
    sig = _signals(now)
    books = _books(0.49, 0.51, bid_size=10.0, more_bids=[(0.48, 5.0)])     # others moved up from 0.48 to 0.49
    st = {"resting_px": {"U": 0.48}, "posted_at": {"U": now - 0.4}, "live_resting": {"U": (0.48, 5.0)}}
    assert tm.quote(_view(sig, now, up_bid=0.49, state=st, books=books))["U"] == (0.48, 5.0)
    assert st["gold"]["side"]["U"] == "hold"
    # After the gap: the bid moves to the new touch.
    st = {"resting_px": {"U": 0.48}, "posted_at": {"U": now - 1.2}, "live_resting": {"U": (0.48, 5.0)}}
    assert tm.quote(_view(sig, now, up_bid=0.49, state=st, books=books))["U"] == (0.49, 5.0)
    # A held bid that the fair value no longer covers by 1c is not held (we are alone at 0.495 over the others).
    books = _books(0.495, 0.51, bid_size=5.0, more_bids=[(0.47, 20.0)])
    st = {"resting_px": {"U": 0.495}, "posted_at": {"U": now - 0.4}, "live_resting": {"U": (0.495, 5.0)}}
    assert tm.quote(_view(sig, now, up_bid=0.495, state=st, books=books))["U"] == (0.47, 5.0)


def test_our_cancelled_bid_still_in_the_book_is_not_an_other_makers_bid():
    now = START + 30.2
    sig = _signals(now)
    ghost = _books(0.48, 0.51, bid_size=5.0, more_bids=[(0.47, 20.0)])      # 0.48: only our cancelled 5 shares
    assert tm.quote(_view(sig, now, books=ghost))["U"] == (0.48, 5.0)          # v1.1 rejoined its own ghost
    st = {"ghost_bids": {"U": [(0.48, 5.0)]}}
    assert tm.quote(_view(sig, now, state=st, books=ghost))["U"] == (0.47, 5.0)


def _climb(books, t, t0=START + 30.2):
    """The other makers' Up touch climbs 1c every 0.1 s from 0.40 to 0.49 (the first seconds of a window)."""
    touch = min(0.40 + round((t - t0) / 0.1) * 0.01, 0.49)
    books.apply(_book("UP", round(touch, 2), 0.51, bid_size=10.0, ask_size=10.0))


def _run_climb(strat, books, clock, seconds=3.0):
    async def run():
        k = 0
        while k * 0.1 <= seconds + 1e-9:
            t = round(START + 30.2 + 0.1 * k, 3)
            clock[0] = t
            _climb(books, t)
            await _turn(strat, t)
            k += 1
        return strat._windows[("s1", "c")]
    return asyncio.run(run())


class _TimedLiveExecutor(_LiveExecutor):
    def __init__(self, clock):
        super().__init__()
        self.clock, self.places = clock, []

    async def place_resting_order(self, row, price, shares, **kw):
        key = await super().place_resting_order(row, price, shares, **kw)
        self.places.append((self.clock[0], row["id"], price, key))
        return key


def test_live_window_posts_at_most_once_a_second_per_token_with_one_bid_at_a_time(monkeypatch):
    """The 2026-11-14 churn: the touch moved every 0.1 s and the live bot re-posted after each confirmed cancel
    (about 2 posts a second). v1.2: at most one post per token per second, the old bid cancelled before the next."""
    strat, books, _, booked, events, clock = _setup(monkeypatch, live=True)
    executor = _TimedLiveExecutor(clock)
    strat.monitor_service.resting_order_executor = executor
    strat._gold_holds["s1"] = (START + 30.0, False)
    _feed(strat, START - 400, START + 35)
    window = _run_climb(strat, books, clock)
    ups = [(t, price, key) for t, oid, price, key in executor.places if oid == "u1"]
    assert 2 <= len(ups) <= 3
    assert all(b[0] - a[0] >= tm.REPLACE_GAP_S - 1e-6 for a, b in zip(ups, ups[1:]))
    # One live bid per token: each Up post after the first comes after the cancel of the one before it.
    calls = executor.calls
    for (_, _, old), (_, _, new) in zip(ups, ups[1:]):
        assert ("cancel", old) in calls
        assert calls.index(("cancel", old)) < calls.index(next(c for c in calls if c[0] == "place" and c[1] == "u1"
                                                              and calls.index(c) > calls.index(("cancel", old))))
    assert sum(1 for c in calls if c[0] == "place" and c[1] == "d1") == 1     # Down's touch never moved
    holds = [row for event, mode, row in events if event == "unquote"]
    assert all(row["reason"] != "requote" or row["tok"] == "U" for row in holds)
    assert not window.state.get("live_guard")


def test_live_window_counts_its_cancelled_bid_as_its_own_for_one_second(monkeypatch):
    strat, books, _, booked, events, clock = _setup(monkeypatch, live=True)
    executor = _TimedLiveExecutor(clock)
    strat.monitor_service.resting_order_executor = executor
    strat._gold_holds["s1"] = (START + 30.0, False)
    _feed(strat, START - 400, START + 35)

    async def run():
        books.apply(_book("UP", 0.48, 0.51, bid_size=10.0, ask_size=10.0))
        clock[0] = START + 30.2
        await _turn(strat, START + 30.2)
        window = strat._windows[("s1", "c")]
        books.apply(_book("UP", 0.49, 0.51, bid_size=10.0, ask_size=10.0))
        clock[0] = START + 31.3                       # after the gap: the Up bid at 0.48 is cancelled for 0.49
        await _turn(strat, START + 31.3)
        clock[0] = START + 31.4
        await _turn(strat, START + 31.4)
        seen = dict(window.state.get("ghost_bids") or {})
        clock[0] = START + 32.5
        await _turn(strat, START + 32.5)
        return seen, dict(window.state.get("ghost_bids") or {})

    seen, later = asyncio.run(run())
    assert seen == {"U": [(0.48, 5.0)]} and later == {}


def test_paper_twin_posts_at_most_once_a_second_per_token(monkeypatch):
    strat, books, executor, booked, events, clock = _setup(monkeypatch)
    _feed(strat, START - 400, START + 35)
    window = _run_climb(strat, books, clock)
    ups = [row for event, mode, row in events if event == "quote" and row["tok"] == "U" and row["placed"]]
    assert 2 <= len(ups) <= 3 and len([p for p in window.placements if p.tok == "U"]) == len(ups)
    assert [row["reason"] for event, mode, row in events if event == "unquote" and row["tok"] == "U"] == \
        ["requote"] * (len(ups) - 1)


class _StakeRefusingExecutor(_LiveExecutor):
    """Refuses every Up bid at the stake check (5 shares at 60c and over pass a 3 USD stop), as on 2026-11-14."""

    def __init__(self):
        super().__init__()
        self.refused = []

    async def place_resting_order(self, row, price, shares, **kw):
        if row["id"] == "u1":
            self.refused.append(price)
            return None
        return await super().place_resting_order(row, price, shares, **kw)

    def resting_refusal(self, order_id):
        return "stake" if order_id == "u1" else None


def test_stake_refusals_are_spaced_and_do_not_close_the_window(monkeypatch):
    strat, books, _, booked, events, clock = _setup(monkeypatch, live=True)
    executor = _StakeRefusingExecutor()
    strat.monitor_service.resting_order_executor = executor
    strat._gold_holds["s1"] = (START + 30.0, False)
    _feed(strat, START - 400, START + 37)

    async def run():
        books.apply(_book("UP", 0.48, 0.51, bid_size=10.0, ask_size=10.0))
        for k in range(61):
            clock[0] = round(START + 30.2 + 0.1 * k, 3)
            await _turn(strat, clock[0])
        return strat._windows[("s1", "c")]

    window = asyncio.run(run())
    assert 6 <= len(executor.refused) <= 7                  # once a second over 6 s, not once a turn
    assert not window.state.get("live_guard") and window.state.get("live_fails", 0) == 0
    assert "D" in window.resting                            # the other token still quotes


def test_the_live_cap_of_posts_per_window():
    from _workers.services.strategies.lab_strategy import LIVE_MAX_PLACES_BY_RULE, REPLACE_GAP_S_BY_RULE
    assert LIVE_MAX_PLACES_BY_RULE["thinmk"] == tm.LIVE_MAX_PLACES == 60
    assert REPLACE_GAP_S_BY_RULE["thinmk"] == tm.REPLACE_GAP_S == 1.0


def _pair_run(strat, books, clock, executor=None):
    """Up and Down bids at 0.48 / 0.49; the Up bid fills; then Binance falls 10 bp and the Down touch goes to 0.67
    (fair Down about 0.89): without the guard the Down bid would follow it (0.48 + 0.67 = 1.15)."""

    async def run():
        books.apply(_book("UP", 0.48, 0.51, bid_size=10.0, ask_size=10.0))
        clock[0] = START + 30.2
        await _turn(strat, START + 30.2)
        window = strat._windows[("s1", "c")]
        if executor is None:
            strat.monitor_service.resting_order_executor.record_market_trade(
                {"asset_id": "UP", "side": "SELL", "price": 0.47, "size": 50})
        else:
            executor.matched["live-1"] = 5.0
        _feed(strat, START + 31, START + 32)
        clock[0] = START + 30.6
        await _turn(strat, START + 30.6)
        after_fill = {t: p.price for t, p in window.resting.items()}
        _feed(strat, START + 32, START + 40, binance=P * 0.999)
        books.apply(_book("UP", 0.30, 0.33, bid_size=10.0, ask_size=10.0))
        for k in range(1, 40):
            clock[0] = round(START + 31.9 + 0.1 * k, 3)
            await _turn(strat, clock[0])
        return window, after_fill

    return asyncio.run(run())


def test_pair_guard_twin_parity_paper_and_live(monkeypatch):
    results = {}
    for live in (False, True):
        strat, books, executor, booked, events, clock = _setup(monkeypatch, live=live)
        live_ex = None
        if live:
            live_ex = _LiveExecutor()
            strat.monitor_service.resting_order_executor = live_ex
            strat._gold_holds["s1"] = (START + 30.0, False)
        _feed(strat, START - 400, START + 31)
        window, after_fill = _pair_run(strat, books, clock, live_ex)
        assert window.filled("U") == 5.0 and window.filled("D") == 0.0
        assert after_fill == {"D": 0.49}                        # the cheap Down bid stays after the fill (0.97)
        assert window.resting == {} and window.state["pair_block"] == ["D"]
        assert [p.price for p in window.placements if p.tok == "D"] == [0.49]
        unq = [(row["tok"], row["reason"]) for event, mode, row in events if event == "unquote"]
        assert ("D", "pair") in unq
        if live:
            assert not any(c[0] == "place" and c[1] == "d1" and c[2] > 0.51 for c in live_ex.calls)
        results[live] = (after_fill, sorted(unq), window.state["pair_block"])
    assert results[False] == results[True]


@pytest.mark.parametrize("stop, rule, placed", [(7.5, "max", {"U", "D"}), (7.5, "strict", set())])
def test_market_cap_keeps_two_sided_bids_as_one_bet(monkeypatch, stop, rule, placed):
    """Control 2: two bids on both outcomes are one bet (one side can lose). Cap max(7.5 / 4, 5 USD) = 5 takes both
    bids of 2.4 USD; the strict cap S / 4 = 1.875 USD refuses both and logs market_cap."""
    from _core import market_cap
    monkeypatch.setattr(market_cap, "RULE", rule)
    monkeypatch.setenv("MARKET_CAP_MODE", "live")
    monkeypatch.setattr(market_cap.cap_usd, "__defaults__", (rule,))
    strat, books, executor, booked, events, clock = _setup(monkeypatch)
    for rows in strat.monitor_service.active_orders["c"].values():
        rows[0]["bot_stop_loss"] = stop
    _feed(strat, START - 400, START + 31)

    async def run():
        books.apply(_book("UP", 0.48, 0.51, bid_size=10.0, ask_size=10.0))
        clock[0] = START + 30.2
        await _turn(strat, START + 30.2)
        return strat._windows[("s1", "c")]

    window = asyncio.run(run())
    assert set(window.resting) == placed
    assert any(event == "market_cap" for event, _, _ in events) == (not placed)


def test_market_cap_dry_mode_logs_and_places(monkeypatch):
    from _core import market_cap
    monkeypatch.delenv("MARKET_CAP_MODE", raising=False)
    monkeypatch.setattr(market_cap.cap_usd, "__defaults__", ("strict",))
    strat, books, executor, booked, events, clock = _setup(monkeypatch)
    for rows in strat.monitor_service.active_orders["c"].values():
        rows[0]["bot_stop_loss"] = 7.5
    _feed(strat, START - 400, START + 31)

    async def run():
        books.apply(_book("UP", 0.48, 0.51, bid_size=10.0, ask_size=10.0))
        clock[0] = START + 30.2
        await _turn(strat, START + 30.2)
        return strat._windows[("s1", "c")]

    window = asyncio.run(run())
    assert set(window.resting) == {"U", "D"}                                   # dry: nothing is refused
    assert any(event == "market_cap_dry" for event, _, _ in events)


@pytest.mark.parametrize("fills, mode, placed", [(30, "live", set()), (29, "live", {"U", "D"}),
                                                  (30, "dry", {"U", "D"})])
def test_day_cap_stops_new_bids_once_the_fills_of_the_et_day_reach_the_cap(monkeypatch, fills, mode, placed):
    """Control 4: the cached count (DB read on a thread) at the cap: no bid (live) or a day_cap_dry line (dry)."""
    from _core import market_cap
    monkeypatch.setenv("DAY_CAP_MODE", mode)
    strat, books, executor, booked, events, clock = _setup(monkeypatch)
    strat._day_cap_refresh = lambda: None
    caps = strat._day_caps()
    caps["day"] = market_cap.et_day(time.time())
    caps["bots"] = {"s1": (30, fills)}
    _feed(strat, START - 400, START + 31)

    async def run():
        books.apply(_book("UP", 0.48, 0.51, bid_size=10.0, ask_size=10.0))
        clock[0] = START + 30.2
        await _turn(strat, START + 30.2)
        return strat._windows[("s1", "c")]

    window = asyncio.run(run())
    assert set(window.resting) == placed
    assert any(event.startswith("day_cap") for event, _, _ in events) == (fills >= 30)


@pytest.mark.parametrize("mode, placed", [("live", set()), ("dry", {"U", "D"})])
def test_day_cap_fails_closed_until_the_count_of_the_day_is_read(monkeypatch, mode, placed):
    """Bug of 2026-11-15 15:56 UTC: right after a restart the count was not read yet and 9 live bids went out."""
    monkeypatch.setenv("DAY_CAP_MODE", mode)
    strat, books, executor, booked, events, clock = _setup(monkeypatch)
    strat._day_cap_refresh = lambda: None                                    # the read has not come back
    _feed(strat, START - 400, START + 31)

    async def run():
        books.apply(_book("UP", 0.48, 0.51, bid_size=10.0, ask_size=10.0))
        clock[0] = START + 30.2
        await _turn(strat, START + 30.2)
        return strat._windows[("s1", "c")]

    assert set(asyncio.run(run()).resting) == placed
