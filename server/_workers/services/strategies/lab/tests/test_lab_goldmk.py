"""goldmk (strategy-lab/mechanism_gold_maker.md, rule v1.1): the gold 15m maker probe. Fair value from the Binance
XAUUSDT futures tape, 5-share bids at min(best bid of the other makers, fair - 1c) in minutes 0 to 5, keep and
re-quote, feed, session, holiday and settle-hold guards, one fill per token, the loss stop with the stake in flight,
the restart recovery, and the order-log lines."""
import asyncio
import dataclasses
import math
import time
from datetime import datetime, timezone
from statistics import NormalDist
from types import SimpleNamespace

import pytest

from _workers.services.execution import order_event_log as oel
from _workers.services.execution.order_execution_service import OrderExecutionService
from _workers.services.streams.crypto_price_stream_service import CryptoPriceStreamService
from _workers.services.streams.order_book_state import OrderBookState
from _workers.services.strategies.lab import gold_maker as gm
from _workers.services.strategies.lab import rules
from _workers.services.strategies.lab.tests.test_lab import _book, _turn
from _workers.services.strategies.lab_strategy import (
    LIVE_MAKER_RULES, LIVE_MAX_PLACES_BY_RULE, PAPER_CANCELS_AHEAD_RULES, QUOTE_LOG_RULES, LabStrategy)

START = int(datetime(2026, 11, 11, 15, 0, tzinfo=timezone.utc).timestamp())    # Wednesday 10:00 ET: in session
END = START + 900
SLUG = f"xau-updown-15m-{START}"
P0 = 3900.0
K = P0 / math.exp(gm.PREMIUM_BP / 1e4)      # the Chainlink open: the futures premium at the open is 19.1 bp


def _price(sec):
    """Before start - 5 s the futures alternate between P0 and P0 + 2 bp each 10 s (a known volatility); flat at P0
    from there, so the fair value is 0.5 until a test moves the price."""
    if sec >= START - 5:
        return P0
    return P0 * (1.0002 if (sec // 10) % 2 else 1.0)


def _tape(until, start=START - 2000):
    tape = gm.Tape()
    for sec in range(start, int(until)):
        tape.add(_price(sec), sec + 0.5, sec + 0.6)
    return tape


def _books(up_bid, up_ask, bid_size=50.0, ask_size=50.0, more_bids=(), more_asks=()):
    """An Up book (the Down book is its mirror) with these tops and more (price, size) levels under them."""
    books = OrderBookState()
    books.link_pair("UP", "DN")
    bids = ([] if up_bid is None else [(up_bid, bid_size)]) + list(more_bids)
    asks = ([] if up_ask is None else [(up_ask, ask_size)]) + list(more_asks)
    books.apply({"event_type": "book", "asset_id": "UP",
                 "bids": [{"price": str(p), "size": str(z)} for p, z in bids],
                 "asks": [{"price": str(p), "size": str(z)} for p, z in asks]})
    return books


def _view(tape, now, up_bid=0.48, up_ask=0.51, state=None, filled=None, params=None, start=START, end=END,
          books=None):
    state = {"ptb": K} if state is None else state
    return rules.View(signals=None, coin="xau", start=start, end=end, now=now, up_bid=up_bid, up_ask=up_ask,
                      state=state, tape=tape, filled={"U": 0.0, "D": 0.0} if filled is None else filled,
                      params=params or {}, books=books if books is not None else _books(up_bid, up_ask),
                      tokens=("UP", "DN"))


def _price_for(tape, fair, now):
    """The futures price that gives F_up = `fair` at `now` (x = z sd)."""
    sd = math.sqrt(tape.sigma(now) ** 2 * (END - now) + gm.SB ** 2)
    return P0 * math.exp(NormalDist().inv_cdf(fair) * sd)


# --- fair value -----------------------------------------------------------------------------------------------


def test_fair_value_is_phi_of_the_move_over_the_open_with_the_premium_taken_out():
    assert gm.fair_up(P0, P0, K, 1e-5, 600) == pytest.approx(0.5)
    sigma, tau = 0.5e-4, 800.0
    price = P0 * math.exp(10e-4)                          # 10 bp over the open
    sd = math.sqrt(sigma ** 2 * tau + gm.SB ** 2)
    assert gm.fair_up(price, P0, K, sigma, tau) == pytest.approx(NormalDist().cdf(10e-4 / sd))
    # The start price only sets the premium: the move is measured against the open of the futures.
    assert gm.fair_up(price, P0, K * 1.001, sigma, tau) == pytest.approx(gm.fair_up(price, P0, K, sigma, tau))
    assert gm.fair_up(P0 * 0.999, P0, K, sigma, 0.0) < 1e-6        # at the end: the side of the open


def test_tape_sigma_is_the_sd_of_10s_log_returns_over_30_minutes_per_root_second():
    now = START + 30.2
    tape = _tape(now)
    points = [math.log(_price(int(now) - 1 - 10 * k)) for k in range(180, -1, -1)]
    returns = [b - a for a, b in zip(points, points[1:])]
    mean = sum(returns) / len(returns)
    want = math.sqrt(sum((r - mean) ** 2 for r in returns) / (len(returns) - 1) / 10)
    assert tape.sigma(now) == pytest.approx(want)
    assert gm.Tape().sigma(now) is None
    assert _tape(now, start=int(now) - 500).sigma(now) is None          # under 600 s of tape: no volatility


def test_tape_open_is_the_last_trade_before_the_start_and_at_most_5s_old():
    tape = gm.Tape()
    tape.add(3901.0, START - 3.2, START - 3.1)
    tape.add(3902.0, START - 0.4, START - 0.3)
    tape.add(3999.0, START + 0.1, START + 0.2)           # at the start: not the open
    assert tape.open_price(START) == 3902.0
    old = gm.Tape()
    old.add(3901.0, START - 6.5, START - 6.4)
    assert old.open_price(START) is None
    assert tape.age_s(START + 1.1) == pytest.approx(1.0) and gm.Tape().age_s(START) == math.inf


def test_session_is_sunday_1815_to_friday_1700_et_without_the_daily_break():
    et = gm.ET

    def at(y, mo, d, h, mi):
        return datetime(y, mo, d, h, mi, tzinfo=et).timestamp()

    assert gm.session_open(at(2026, 11, 11, 10, 0))            # Wednesday morning
    assert not gm.session_open(at(2026, 11, 11, 17, 0))        # the daily break
    assert not gm.session_open(at(2026, 11, 11, 18, 14))
    assert gm.session_open(at(2026, 11, 11, 18, 15))
    assert gm.session_open(at(2026, 11, 13, 16, 59)) and not gm.session_open(at(2026, 11, 13, 17, 0))   # Friday
    assert not gm.session_open(at(2026, 11, 14, 12, 0))        # Saturday
    assert not gm.session_open(at(2026, 11, 15, 18, 14)) and gm.session_open(at(2026, 11, 15, 18, 15))  # Sunday


# --- quotes -----------------------------------------------------------------------------------------------------


def test_bids_both_tokens_at_the_best_bid_capped_at_fair_minus_1c():
    now = START + 30.2
    tape = _tape(now)
    state = {"ptb": K}
    assert gm.quote(_view(tape, now, 0.48, 0.51, state)) == {"U": (0.48, 5.0), "D": (0.49, 5.0)}   # fair 0.50
    assert state["gold"]["fair_up"] == pytest.approx(0.5) and state["gold"]["premium_bp"] == pytest.approx(19.1)
    assert state["open_px"] == P0
    tape.add(_price_for(tape, 0.535, now), now - 0.1, now)    # Up fair 0.535: cap 0.52; Down fair 0.465: cap 0.45
    out = gm.quote(_view(tape, now, 0.50, 0.53, {"ptb": K}))
    assert out == {"U": (0.5, 5.0), "D": (0.45, 5.0)}         # Up at its best bid (under the cap); Down at its cap


def test_no_bid_without_a_best_bid_outside_20c_to_80c_or_at_the_ask():
    now = START + 30.2
    tape = _tape(now)
    assert gm.quote(_view(tape, now, None, 0.51)) == {"D": (0.49, 5.0)}           # no Up bid in the book
    tape.add(_price_for(tape, 0.86, now), now - 0.1, now)
    st = {"ptb": K}
    assert gm.quote(_view(tape, now, 0.84, 0.86, st)) == {}                       # Up 0.84 over 80c, Down 0.13
    assert st["gold"]["side"] == {"U": "band", "D": "band"}
    tape.add(P0, now - 0.05, now)                                                  # back to fair 0.50
    st = {"ptb": K}
    assert gm.quote(_view(tape, now, 0.48, 0.48, st)) == {"D": (0.49, 5.0)}         # Up bid at its own ask
    assert st["gold"]["side"]["U"] == "cross"
    st = {"ptb": K}
    assert gm.quote(_view(gm.Tape(), now, 0.48, 0.51, st)) == {} and st["gold"]["why"] == "no_feed"


def test_a_bid_keeps_its_price_until_its_target_moves_2c_or_the_fair_moves_2c():
    now = START + 30.2
    tape = _tape(now)
    state = {"ptb": K}
    assert gm.quote(_view(tape, now, 0.48, 0.51, state))["U"] == (0.48, 5.0)
    assert gm.quote(_view(tape, now, 0.47, 0.50, state))["U"] == (0.48, 5.0)   # best bid 1c lower: keep
    assert gm.quote(_view(tape, now, 0.46, 0.49, state))["U"] == (0.46, 5.0)   # 2c lower: follow it
    tape.add(_price_for(tape, 0.515, now), now - 0.1, now)                     # Up fair +1.5c: cap 0.50
    assert gm.quote(_view(tape, now, 0.47, 0.50, state))["U"] == (0.46, 5.0)   # target 0.47 is 1c away: keep
    tape.add(_price_for(tape, 0.525, now), now - 0.05, now)                    # fair +2.5c since the placement
    assert gm.quote(_view(tape, now, 0.47, 0.50, state))["U"] == (0.47, 5.0)   # re-quoted at the new target
    tape.add(_price_for(tape, 0.475, now), now - 0.02, now)                    # Up fair 0.475: cap 0.46
    assert gm.quote(_view(tape, now, 0.47, 0.50, state))["U"] == (0.46, 5.0)   # over its cap: down at once


def test_feed_guard_no_new_bid_after_1s_and_resting_bids_pulled_after_3s():
    tape = _tape(START + 30)                     # last trade at START + 29.5
    state = {"ptb": K}
    assert gm.quote(_view(tape, START + 30.0, state=state)) == {"U": (0.48, 5.0), "D": (0.49, 5.0)}
    state["resting_px"] = {"U": 0.48}            # only the Up bid rests (the Down post was refused)
    out = gm.quote(_view(tape, START + 31.5, state=state))                     # 2 s old: keep Up, no new Down
    assert out == {"U": (0.48, 5.0)} and state["gold"]["side"]["D"] == "feed_age"
    out = gm.quote(_view(tape, START + 32.6, state=state))                     # 3.1 s old: pull everything
    assert out == {} and state["gold"]["why"] == "feed" and state["held"] == {}
    params = {"feed_pull_ms": 5000}
    assert gm.quote(_view(tape, START + 32.6, state={"ptb": K}, params=params)) == {}   # no resting bid: none new


def test_no_quotes_out_of_session_without_the_strike_or_with_an_odd_premium():
    now = START + 30.2
    tape = _tape(now)
    st = {}
    assert gm.quote(_view(tape, now, state=st)) == {} and st["gold"]["why"] == "no_strike"
    st = {"ptb": K * 1.0012}                                                   # premium 7.1 bp: 12 bp off
    assert gm.quote(_view(tape, now, state=st)) == {} and st["gold"]["why"] == "premium"
    sat = int(datetime(2026, 11, 14, 15, 0, tzinfo=timezone.utc).timestamp())
    st = {"ptb": K}
    assert gm.quote(_view(tape, sat + 30, state=st, start=sat, end=sat + 900)) == {}
    assert st["gold"]["why"] == "session"
    st = {"ptb": K}
    assert gm.quote(_view(tape, now, state=st, end=START + 300)) == {} and st["gold"]["why"] == "series"


def test_one_fill_per_token_and_the_inventory_caps():
    now = START + 30.2
    tape = _tape(now)
    assert gm.quote(_view(tape, now, filled={"U": 2.0, "D": 0.0})) == {"D": (0.49, 5.0)}   # a partial fill closes Up
    st = {"ptb": K}
    assert gm.quote(_view(tape, now, state=st, filled={"U": 5.0, "D": 5.0})) == {}
    assert st["gold"]["why"] == "inventory"


def test_rule_registration_live_and_the_calibrated_paper_queue():
    maker = rules.MAKER_RULES["goldmk"]
    assert (maker.begin(START, END), maker.stop(START, END)) == (START + 2, END - 600)
    assert maker.inputs == frozenset({"gold", "books"}) and rules.resolve("goldmk")[2] is maker
    assert rules.rule_name("xau_lab_goldmk_15m", "_lab_") == "goldmk"
    assert "goldmk" in LIVE_MAKER_RULES and "goldmk" not in PAPER_CANCELS_AHEAD_RULES and "goldmk" in QUOTE_LOG_RULES
    assert LIVE_MAX_PLACES_BY_RULE["goldmk"] == 400
    strat = LabStrategy(None)
    assert strat.extract_coin_type("xau_lab_goldmk_15m") == "xau"
    assert strat._extract_market_type("xau_lab_goldmk_15m") == "15m"


def test_strike_and_outcome_from_the_gamma_event():
    assert gm.strike_from_event({"eventMetadata": {"priceToBeat": "3880.5"}}) == 3880.5
    assert gm.strike_from_event({"eventMetadata": {}}) is None and gm.strike_from_event(None) is None
    assert gm.outcome_from_event({"eventMetadata": {"priceToBeat": 3880.5, "finalPrice": 3880.5}}) == "U"
    assert gm.outcome_from_event({"eventMetadata": {"priceToBeat": 3880.5, "finalPrice": 3880.4}}) == "D"
    assert gm.outcome_from_event({"markets": [{"closed": True, "outcomePrices": '["0", "1"]'}]}) == "D"
    assert gm.outcome_from_event({"markets": [{"closed": False, "outcomePrices": '["0.5", "0.5"]'}]}) is None


# --- the strategy: paper twin, stop, order log -----------------------------------------------------------------


def _setup(monkeypatch, live=False, stop_view=None):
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
        stop_loss_view=lambda strat_id: stop_view,
        stop_strategy_with_resting=lambda strat_id: {"cancelled": ["u1", "d1"]},
    )
    executor._paper_fee_info = lambda token_id, condition_id: (0.07, 1.0)
    executor._schedule_markouts = lambda row, mode: None          # the book markouts wait 60 s of real time
    monkeypatch.setattr(oel.order_event_log, "emit", lambda event, mode=None, **row: events.append((event, mode, row)))
    monkeypatch.setattr(LabStrategy, "GOLD_MARKOUT_HORIZONS_S", ())

    def row(oid, outcome, token):
        return {"id": oid, "outcome": outcome, "token_id": token, "status": "started", "strat_id": "s1",
                "strat_name": "xau_lab_goldmk_15m", "order_size_usdc": 5.0, "live_trading": live,
                "market_slug": SLUG, "expires_at": datetime.fromtimestamp(END, timezone.utc)}

    monitor = SimpleNamespace(
        active_orders={"c": {"UP": [row("u1", "up", "UP")], "DN": [row("d1", "down", "DN")]}},
        websocket_service=SimpleNamespace(order_books=books), resting_order_executor=executor,
        _as_utc=lambda dt: dt, _handle_triggered_order=None)
    strat = LabStrategy(monitor)
    strat._gold_strikes[SLUG] = K
    clock = [START]
    strat._now = lambda: clock[0]
    return strat, books, executor, booked, events, clock


def _feed(strat, t0, t1):
    """One futures trade each second of [t0, t1), at x.5 s, received 100 ms later."""
    for sec in range(int(t0), int(t1)):
        ms = int((sec + 0.5) * 1000)
        strat.record_crypto_price({"symbol": "xauusdt", "stream": "perp_spot", "value": _price(sec),
                                   "timestamp": ms, "received_timestamp": ms + 100})


def test_paper_window_quotes_in_minutes_0_to_5_and_cancels_at_end_minus_600(monkeypatch):
    strat, books, executor, booked, events, clock = _setup(monkeypatch)
    _feed(strat, START - 2000, START + 30)
    assert strat.gold_tape.price == P0 and strat.signals.binance_at("xau@perp", START + 30) is None

    async def run():
        books.apply(_book("UP", 0.48, 0.51, bid_size=50.0, ask_size=50.0))
        clock[0] = START + 30.2
        await _turn(strat, START + 30.2)
        window = strat._windows[("s1", "c")]
        prices = {t: p.price for t, p in window.resting.items()}
        cancels_ahead = {executor._paper_resting.orders[p.key].cancels for p in window.resting.values()}
        _feed(strat, START + 30, END - 600)
        clock[0] = END - 600
        await _turn(strat, END - 600)
        return window, prices, cancels_ahead

    window, prices, cancels_ahead = asyncio.run(run())
    assert prices == {"U": 0.48, "D": 0.49} and cancels_ahead == {False}
    assert window.done and window.resting == {}
    quotes = [(mode, row) for event, mode, row in events if event == "quote"]
    assert {(q["tok"], q["price"], q["placed"]) for _, q in quotes} == {("U", 0.48, True), ("D", 0.49, True)}
    mode, q = quotes[0]
    assert mode == "paper" and q["rule"] == "goldmk" and q["key"].startswith("paper-")
    assert q["fair_up"] == pytest.approx(0.5) and q["ptb"] == pytest.approx(K) and q["px"] == P0
    assert q["level_shown"] == 50.0 and q["premium_bp"] == pytest.approx(19.1) and q["feed_age_ms"] < 1000
    assert {row["reason"] for event, mode, row in events if event == "unquote"} == {"stop"}


def test_paper_fill_closes_the_token_and_is_logged(monkeypatch):
    strat, books, executor, booked, events, clock = _setup(monkeypatch)
    _feed(strat, START - 2000, START + 30)

    async def run():
        books.apply(_book("UP", 0.48, 0.51, bid_size=50.0, ask_size=50.0))
        clock[0] = START + 30.2
        await _turn(strat, START + 30.2)
        window = strat._windows[("s1", "c")]
        executor.record_market_trade({"asset_id": "UP", "side": "SELL", "price": 0.47, "size": 50})  # through 0.48
        _feed(strat, START + 30, START + 31)
        for k in range(1, 6):
            clock[0] = START + 30.2 + 0.1 * k
            await _turn(strat, clock[0])
        return window

    window = asyncio.run(run())
    assert window.filled("U") == 5.0 and set(window.resting) == {"D"}
    assert len([p for p in window.placements if p.tok == "U"]) == 1         # no second Up bid
    fills = [row for event, mode, row in events if event == "gold_fill"]
    assert len(fills) == 1 and fills[0]["tok"] == "U" and fills[0]["price"] == 0.48
    assert fills[0]["fair"] == pytest.approx(0.5) and fills[0]["edge_c"] == pytest.approx(2.0)
    assert [row["reason"] for event, mode, row in events if event == "unquote"] == ["filled"]


def test_feed_pause_pulls_the_bids_and_a_new_trade_brings_them_back(monkeypatch):
    strat, books, executor, booked, events, clock = _setup(monkeypatch)
    _feed(strat, START - 2000, START + 30)                   # last trade at START + 29.5

    async def run():
        states = []
        books.apply(_book("UP", 0.48, 0.51, bid_size=50.0, ask_size=50.0))
        for t in (30.2, 31.6, 32.6):                         # 0.7 s, 2.1 s, 3.1 s after the last trade
            clock[0] = START + t
            await _turn(strat, START + t)
            states.append({k: p.price for k, p in strat._windows[("s1", "c")].resting.items()})
        strat.record_crypto_price({"symbol": "xauusdt", "stream": "perp_spot", "value": P0,
                                   "timestamp": int((START + 32.7) * 1000),
                                   "received_timestamp": int((START + 32.8) * 1000)})
        clock[0] = START + 32.9
        await _turn(strat, START + 32.9)
        states.append({k: p.price for k, p in strat._windows[("s1", "c")].resting.items()})
        return states

    states = asyncio.run(run())
    assert states == [{"U": 0.48, "D": 0.49}, {"U": 0.48, "D": 0.49}, {}, {"U": 0.48, "D": 0.49}]
    assert {row["reason"] for event, mode, row in events if event == "unquote"} == {"feed"}


def test_the_bot_stop_loss_blocks_every_bid(monkeypatch):
    from _services import bot_twins
    monkeypatch.setattr(bot_twins, "pair_ids", lambda strat_id, user_id=None, create=True: [strat_id])
    view = {"stop_loss": 5.0, "strat_pnl": -5.0, "positions": [], "is_active": True}
    strat, books, executor, booked, events, clock = _setup(monkeypatch, stop_view=view)
    _feed(strat, START - 2000, START + 30)

    async def run():
        books.apply(_book("UP", 0.48, 0.51, bid_size=50.0, ask_size=50.0))
        clock[0] = START + 30.2
        await _turn(strat, START + 30.2)
        return strat._windows[("s1", "c")]

    window = asyncio.run(run())
    assert window.resting == {} and window.placements == [] and executor._paper_resting.orders == {}
    assert any(event == "stop_loss" for event, mode, row in events)
    assert {row["placed"] for event, mode, row in events if event == "quote"} == {False}


def test_live_guard_allows_400_bids_a_window_for_goldmk(monkeypatch):
    strat, books, executor, booked, events, clock = _setup(monkeypatch, live=True)
    window = SimpleNamespace(placements=[None] * 399, state={}, rule="goldmk", rows={"U": {"market_slug": SLUG}})
    assert not strat._live_guard(window)
    window.placements.append(None)
    assert strat._live_guard(window)
    other = SimpleNamespace(placements=[None] * strat.LIVE_MAX_PLACES, state={}, rule="touchprobe",
                            rows={"U": {"market_slug": SLUG}})
    assert strat._live_guard(other)


def test_strike_read_is_shared_by_the_twins_and_retried(monkeypatch):
    strat, books, executor, booked, events, clock = _setup(monkeypatch)
    strat._gold_strikes.clear()
    answers = [{"eventMetadata": {}}, {"eventMetadata": {"priceToBeat": K}}]
    calls = []

    def get_event(slug, timeout):
        calls.append(slug)
        return answers[min(len(calls) - 1, 1)]

    strat.polymarket_api = SimpleNamespace(get_event_by_slug=get_event)
    a = SimpleNamespace(state={}, rows={"U": {"market_slug": SLUG}}, start=START, clock=START + 0.5, live=False,
                        rule="goldmk")
    b = SimpleNamespace(state={}, rows={"U": {"market_slug": SLUG}}, start=START, clock=START + 0.5, live=True,
                        rule="goldmk")

    async def run():
        strat._gold_strike(a)                            # before start + 1 s: no read
        a.clock = START + 1.2
        strat._gold_strike(a)
        await asyncio.gather(*list(strat._tasks))      # no priceToBeat yet
        strat._gold_strike(a)                            # inside the 3 s retry time: no read
        a.clock = START + 4.3
        strat._gold_strike(a)
        await asyncio.gather(*list(strat._tasks))
        b.clock = START + 4.4
        strat._gold_strike(b)                            # the twin takes the value read for the market

    asyncio.run(run())
    assert calls == [SLUG, SLUG] and a.state["ptb"] == K and b.state["ptb"] == K


def test_settle_line_per_filled_token_after_the_resolution(monkeypatch):
    strat, books, executor, booked, events, clock = _setup(monkeypatch)
    strat.polymarket_api = SimpleNamespace(
        get_event_by_slug=lambda slug, timeout: {"eventMetadata": {"priceToBeat": K, "finalPrice": K * 1.0001}})
    clock[0] = END + 100
    window = SimpleNamespace(rows={"U": {"market_slug": SLUG, "strat_id": "s1", "id": "u1", "token_id": "UP"},
                                   "D": {"market_slug": SLUG, "strat_id": "s1", "id": "d1", "token_id": "DN"}},
                             end=END, live=False, rule="goldmk")
    asyncio.run(strat._gold_settle(window, [("U", 0.48, 5.0, "k1"), ("D", 0.49, 5.0, "k2")]))
    settle = {row["tok"]: row for event, mode, row in events if event == "gold_settle"}
    assert settle["U"]["outcome"] == "U" and settle["U"]["pnl_c"] == pytest.approx(52.0)
    assert settle["D"]["pnl_c"] == pytest.approx(-49.0) and settle["D"]["rebate_c"] == pytest.approx(0.3499, abs=1e-3)


# --- the futures feed --------------------------------------------------------------------------------------------


def test_the_gold_futures_come_on_their_own_socket_with_every_trade():
    service = CryptoPriceStreamService(["btcusdt"], include_binance=False, perp_direct=True,
                                       perp_extra_symbols=("XAUUSDT", "btcusdt"))
    assert service.perp_extra_symbols == ["xauusdt"]                 # a crypto symbol stays on the main socket
    msg = {"e": "trade", "E": 1794612499749, "s": "XAUUSDT", "p": "3887.90", "q": "0.002", "X": "MARKET",
           "T": 1794612499749}
    assert service._normalize_perp_trade(msg, 1794612499850) is None                 # not a main-socket symbol
    update = service._normalize_perp_trade(msg, 1794612499850, service.perp_extra_symbols)
    assert update["symbol"] == "xauusdt" and update["stream"] == "perp_spot" and update["value"] == 3887.90


def test_a_gold_perp_update_feeds_the_tape_only():
    strat = LabStrategy(None)
    strat.record_crypto_price({"symbol": "xauusdt", "stream": "perp_spot", "value": 3900.0,
                               "timestamp": 1794612499749, "received_timestamp": 1794612499850})
    assert strat.gold_tape.price == 3900.0 and strat.gold_tape.trade_s == pytest.approx(1794612499.749)
    assert strat.signals.binance_at("xau@perp", 1794612500.0) is None


class _LiveExecutor:
    """Stand-in for the live resting-order path: keys live-1, live-2, ...; fills are set by the test."""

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


def test_live_window_logs_the_queue_estimate_the_fill_and_its_markouts(monkeypatch):
    strat, books, _, booked, events, clock = _setup(monkeypatch, live=True)
    executor = _LiveExecutor()
    strat.monitor_service.resting_order_executor = executor
    monkeypatch.setattr(LabStrategy, "GOLD_MARKOUT_HORIZONS_S", (0,))
    _feed(strat, START - 2000, START + 30)

    async def run():
        books.apply(_book("UP", 0.48, 0.51, bid_size=50.0, ask_size=50.0))
        clock[0] = START + 30.2
        await _turn(strat, START + 30.2)                    # places live-1 (Up 0.48) and live-2 (Down 0.49)
        clock[0] = START + 30.3
        await _turn(strat, START + 30.3)                    # first poll: 50 shown, 5 ours: at most 45 ahead
        books.apply(_book("UP", 0.48, 0.51, bid_size=30.0, ask_size=50.0))
        clock[0] = START + 30.9
        await _turn(strat, START + 30.9)                    # next poll: at most 25 ahead
        executor.matched["live-1"] = 5.0
        clock[0] = START + 31.5
        await _turn(strat, START + 31.5)                    # the poll reads the fill
        return strat._windows[("s1", "c")]

    window = asyncio.run(run())
    up_places = [c for c in executor.calls if c[0] == "place" and c[1] == "u1"]
    assert up_places == [("place", "u1", 0.48, 5.0)] and window.filled("U") == 5.0
    queue = [(row["key"], row["ahead_max"]) for event, mode, row in events if event == "queue_est"]
    assert ("live-1", 45.0) in queue and ("live-1", 25.0) in queue
    assert all(mode == "live" for event, mode, row in events if event in ("quote", "queue_est", "gold_fill"))
    fill = [row for event, mode, row in events if event == "gold_fill"]
    assert [(row["tok"], row["price"], row["shares"]) for row in fill] == [("U", 0.48, 5.0)]
    assert fill[0]["anchor"] == "seen" and fill[0]["detect_lag_s"] == 0.0     # no print in the book: the poll time
    marks = [row for event, mode, row in events if event == "gold_markout"]
    assert len(marks) == 1 and marks[0]["horizon_s"] == 0 and marks[0]["markout_c"] == pytest.approx(2.0)
    assert marks[0]["mid"] == pytest.approx(0.495) and marks[0]["mid_markout_c"] == pytest.approx(1.5)
    # The bids expire shortly after the rule's stop (end - 600 s), not after the market end, and count their stake.
    assert executor.kw == {"paper_cancels_ahead": False, "expires_s": END - 600, "stake_in_flight": True} or \
        executor.kw == {"expires_s": END - 600, "stake_in_flight": True}


# --- v1.1: the review fixes of PR #208 ----------------------------------------------------------------------------


def test_our_own_bid_is_never_the_best_bid_of_the_rule_live_or_twin():
    """Live reads the public book, which holds our bid: a level that only our shares hold is not a target. The twin
    takes out its live sibling's bid the same way, so both follow one rule."""
    now = START + 30.2
    tape = _tape(now)
    alone = _books(0.48, 0.51, bid_size=5.0, more_bids=[(0.47, 20.0)])      # only our 5 shares at 0.48
    for key in ("live_resting", "sibling_resting"):
        state = {"ptb": K, key: {"U": (0.48, 5.0)}}
        assert gm.quote(_view(tape, now, state=state, books=alone))["U"] == (0.47, 5.0)
        state = {"ptb": K, key: {"U": (0.48, 5.0)}}
        shared = _books(0.48, 0.51, bid_size=12.0, more_bids=[(0.47, 20.0)])  # 7 shares of others with ours
        assert gm.quote(_view(tape, now, state=state, books=shared))["U"] == (0.48, 5.0)
    # The book does not show our new bid yet (3 shares under our 5): all 3 are others'.
    state = {"ptb": K, "live_resting": {"U": (0.48, 5.0)}}
    assert gm.quote(_view(tape, now, state=state, books=_books(0.48, 0.51, bid_size=3.0)))["U"] == (0.48, 5.0)
    # Only our bid in the whole book: no bid (never make or hold a level alone).
    state = {"ptb": K, "live_resting": {"U": (0.48, 5.0)}}
    assert "U" not in gm.quote(_view(tape, now, state=state, books=_books(0.48, 0.51, bid_size=5.0)))
    assert state["gold"]["side"]["U"] == "no_bid"
    assert gm.others_bid(None, []) is None


def test_no_quotes_on_holidays_and_while_the_settle_hold_is_on():
    tape = _tape(START + 31)
    thanks = int(datetime(2026, 11, 26, 15, 0, tzinfo=timezone.utc).timestamp())    # Thanksgiving 10:00 ET
    st = {"ptb": K}
    assert gm.quote(_view(tape, thanks + 30, state=st, start=thanks, end=thanks + 900)) == {}
    assert st["gold"]["why"] == "holiday"
    eve = datetime(2026, 11, 25, 19, 0, tzinfo=gm.ET).timestamp()                    # its trading day starts 18:00
    assert gm.holiday(eve) and not gm.holiday(datetime(2026, 11, 25, 16, 0, tzinfo=gm.ET).timestamp())
    assert not gm.holiday(START)
    st = {"ptb": K, "settle_hold": True}
    assert gm.quote(_view(tape, START + 30.2, state=st)) == {} and st["gold"]["why"] == "settle_hold"
    assert st["feed_stats"]["why_settle_hold"] == 1 and st["feed_stats"]["turns"] == 1


def test_feed_age_takes_the_receive_time_when_the_box_clock_is_behind():
    tape = gm.Tape()
    # The box clock is 4 s behind Binance: each trade arrives with a receive time 3.8 s before its trade time.
    for sec in range(START - 2000, START + 31):
        tape.add(_price(sec), sec + 0.5, sec + 0.5 - 3.8)
    assert tape.age_s(START + 30.7) == pytest.approx(4.0)       # the trade time alone says 0.2 s
    st = {"ptb": K}
    assert gm.quote(_view(tape, START + 30.7, state=st)) == {} and st["gold"]["why"] == "feed"
    assert tape.latency_ms() == pytest.approx(-3800.0)


def test_tape_price_at_a_past_time_move_and_the_sigma_memo_after_a_late_trade():
    tape = gm.Tape()
    tape.add(100.0, 10.2, 10.3)
    tape.add(101.0, 10.7, 10.8)
    tape.add(102.0, 11.4, 11.5)
    assert tape.price_at(10.5) == 100.0 and tape.price_at(11.0) == 101.0 and tape.price_at(12.0) == 102.0
    assert tape.price_at(10.0) is None
    assert tape.move_bp(11.5, 1.0) == pytest.approx((102.0 / 100.0 - 1) * 1e4)
    # A late trade that changes an existing bar at or before the memo's top second clears the memo.
    now = START + 30.2
    tape = _tape(now)
    before = tape.sigma(now)
    late = int(now) - 11                              # an existing bar inside the memo's points
    tape.add(_price(late) * 1.003, late + 0.9, now)
    fresh = _tape(now)
    fresh.add(_price(late) * 1.003, late + 0.9, now)
    assert tape.sigma(now) == pytest.approx(fresh.sigma(now)) and tape.sigma(now) != pytest.approx(before)


def _staked_executor(stop_view):
    executor = OrderExecutionService()
    executor.set_order_books(_books(0.48, 0.51))
    executor.future_orders_service = SimpleNamespace(stop_loss_view=lambda strat_id: stop_view)
    executor._log_order_event = lambda *args, **kwargs: None
    return executor


def test_the_stake_in_flight_keeps_the_worst_loss_inside_the_stop():
    view = {"stop_loss": 5.0, "strat_pnl": -2.0, "positions": [], "is_active": True}
    executor = _staked_executor(view)

    async def place(row, price):
        return await executor.place_resting_order(row, price, 5.0, stake_in_flight=True)

    def row(oid, token):
        return {"id": oid, "token_id": token, "strat_id": "s1", "condition_id": "c", "live_trading": False}

    async def run():
        executor._order_is_paper = lambda order: asyncio.sleep(0, True)
        up = await place(row("u1", "UP"), 0.48)                  # worst 2.40: -2 - 2.40 > -5
        down = await place(row("d1", "DN"), 0.49)                # worst max(2.40, 2.45): the pair hedges
        worst_pair = executor._stake_in_flight("s1")
        third = await place(row("u2", "UP2"), 0.60)              # another market: 2.45 + 3.00 passes the stop
        executor._paper_resting.on_trade({"asset_id": "UP", "side": "SELL", "price": 0.47, "size": 50})
        filled = await executor.cancel_resting_order(row("u1", "UP"), up)       # 5 matched, kept until booked
        after = executor._stake_in_flight("s1")
        return up, down, worst_pair, third, filled, after

    up, down, worst_pair, third, filled, after = asyncio.run(run())
    assert up and down and third is None
    assert worst_pair == pytest.approx(2.45)
    # Up filled (5 at 0.48) and Down rests: Down wins -> lose 2.40; Up wins -> win 2.60 less the open Down 2.45.
    assert filled == 5.0 and after == pytest.approx(2.40)
    # A staked bid is never refused when it is not staked (other bots keep the old check).
    assert executor._stake_in_flight("other") == 0.0


def test_a_known_result_marks_an_ended_position_and_the_settle_hold_count():
    executor = OrderExecutionService()
    executor.set_order_books(OrderBookState())
    ended = START - 10
    position = {"token_id": "OLD", "shares": 5.0, "cost": 2.4, "ends_at": ended}
    assert executor._mark_position(position, live=True) == (0.0, True)        # no book after the end: 0
    view = {"stop_loss": 5.0, "strat_pnl": 0.0, "is_active": True, "positions": [position]}
    executor.future_orders_service = SimpleNamespace(stop_loss_view=lambda strat_id: view)
    assert executor.ended_unsettled_positions("s1") == 1
    executor.note_settlement("OLD", 1.0)
    assert executor._mark_position(position, live=True) == (5.0, True)
    assert executor.ended_unsettled_positions("s1") == 0
    view["stop_loss"] = None
    assert executor.ended_unsettled_positions("s1") is None


def test_live_gtd_expiration_follows_the_rule_stop():
    import time as _time

    class Client:
        def __init__(self):
            self.expirations = []

        def place_post_only_buy(self, *, asset_id, price, size, expiration):
            self.expirations.append(expiration)
            return {"success": True, "orderID": "0xkey"}

    client = Client()
    executor = OrderExecutionService()

    async def not_paper(order):
        return False

    async def authenticated(user_id):
        return client

    async def tick(token_id, client, force_refresh=False):
        return 0.01

    executor._order_is_paper = not_paper
    executor._get_authenticated_client = authenticated
    executor._get_tick_size = tick
    executor._log_order_event = lambda *args, **kwargs: None
    executor._mark_resting_placement = lambda row_id, key: asyncio.sleep(0)
    stop = _time.time() + 290
    order = {"id": "o1", "user_id": "u", "token_id": "T",
             "expires_at": datetime.fromtimestamp(stop + 600, timezone.utc)}
    assert asyncio.run(executor.place_resting_order(order, 0.5, 5, expires_s=stop)) == "0xkey"
    assert client.expirations[0] == math.ceil(stop) + executor.RESTING_ORDER_EXPIRY_GRACE_SECONDS
    assert asyncio.run(executor.place_resting_order(order, 0.5, 5, expires_s=_time.time() + 5)) == "0xkey"
    assert client.expirations[1] >= int(_time.time()) + executor.RESTING_ORDER_MIN_EXPIRY_S - 1


def test_shutdown_cancels_every_live_resting_bid():
    executor = OrderExecutionService()
    cancelled = []

    async def cancel(order, key):
        cancelled.append(key)
        executor._live_cancel_status[key] = "canceled"
        return 0.0

    executor.cancel_resting_order = cancel
    executor._live_resting = {"s1": {"k1": ({"id": "u1"}, 0.0), "k2": ({"id": "d1"}, 0.0)},
                              "s2": {"k3": ({"id": "x"}, 0.0)}}
    assert asyncio.run(executor.drain(timeout_s=0.1)) == 0
    assert sorted(cancelled) == ["k1", "k2", "k3"] and executor._draining


def test_the_shutdown_sends_a_failed_cancel_again_but_not_a_not_canceled_one(monkeypatch):
    executor = OrderExecutionService()
    monkeypatch.setattr(OrderExecutionService, "STOP_CANCEL_RETRY_S", 0.01)
    answers = {"k1": ["error", "error", "canceled"], "k2": ["not_canceled"]}
    cancelled = []

    async def cancel(order, key):
        cancelled.append(key)
        executor._live_cancel_status[key] = answers[key].pop(0)
        return 0.0

    executor.cancel_resting_order = cancel
    executor._live_resting = {"s1": {"k1": ({"id": "u1"}, 0.0), "k2": ({"id": "d1"}, 0.0)}}
    asyncio.run(executor.drain(timeout_s=0.1))
    assert cancelled.count("k1") == 3 and cancelled.count("k2") == 1


class _SlowPostClient:
    """A post-only post that takes `post_s` in its thread; cancels answer canceled."""

    def __init__(self, post_s):
        self.post_s, self.cancels = post_s, []

    def place_post_only_buy(self, **kwargs):
        time.sleep(self.post_s)
        return {"orderID": "0xkey", "success": True, "status": "live"}

    def cancel_order(self, key):
        self.cancels.append(key)
        return {"canceled": [key]}

    def get_order(self, key):
        return {"size_matched": "0", "price": "0.48", "original_size": "5", "status": "CANCELED"}


def _live_resting_executor(client):
    executor = OrderExecutionService()

    async def is_paper(order):
        return False

    async def no_stop(order, mode, stake=None):
        return None

    async def get_client(user_id):
        return client

    async def tick(token_id, client, force_refresh=False):
        return 0.01

    executor._order_is_paper = is_paper
    executor._stop_loss_hit = no_stop
    executor._get_authenticated_client = get_client
    executor._get_tick_size = tick
    executor._mark_resting_placement = lambda row_id, key: _noop()
    return executor


def _resting_row():
    return {"id": "u1", "token_id": "UP", "strat_id": "s1", "live_trading": True,
            "expires_at": datetime.fromtimestamp(time.time() + 900, timezone.utc)}


def test_the_shutdown_waits_for_a_resting_post_in_flight_and_cancels_its_bid():
    client = _SlowPostClient(0.3)
    executor = _live_resting_executor(client)

    async def run():
        post = asyncio.create_task(executor.place_resting_order(_resting_row(), 0.48, 5.0))
        await asyncio.sleep(0.05)               # the post is in its thread when the shutdown starts
        left = await executor.drain(2.0)
        return left, await post

    left, key = asyncio.run(run())
    assert left == 0 and key == "0xkey"
    assert client.cancels == ["0xkey"] and executor.cancel_confirmed("0xkey")
    assert "0xkey" not in executor._live_resting.get("s1", {})


def test_a_resting_bid_that_lands_after_the_shutdown_sweep_is_cancelled_by_its_post():
    client = _SlowPostClient(0.3)
    executor = _live_resting_executor(client)

    async def run():
        post = asyncio.create_task(executor.place_resting_order(_resting_row(), 0.48, 5.0))
        await asyncio.sleep(0.05)
        left = await executor.drain(0.01)       # the drain gives up before the post comes back
        swept = list(client.cancels)
        return left, swept, await post

    left, swept, key = asyncio.run(run())
    assert left == 1 and swept == [] and key == "0xkey"
    assert client.cancels == ["0xkey"] and executor.cancel_confirmed("0xkey")


class _RecoverExecutor(_LiveExecutor):
    def __init__(self, records):
        super().__init__()
        self.records = records

    async def read_resting_order(self, row, key):
        self.calls.append(("read", key))
        return self.records.get(key)


def test_a_live_window_reads_back_and_cancels_the_bid_a_restart_left(monkeypatch):
    strat, books, _, booked, events, clock = _setup(monkeypatch, live=True)
    rows = strat.monitor_service.active_orders["c"]
    rows["UP"][0]["polymarket_order_id"] = "old-up"        # placed by the process before the restart
    rows["DN"][0]["polymarket_order_id"] = "old-dn"
    monkeypatch.setattr(LabStrategy, "_gold_settle_later", lambda self, window: None)
    executor = _RecoverExecutor({"old-up": {"price": 0.48, "size": 5.0, "matched": 5.0, "status": "MATCHED"},
                                 "old-dn": {"price": 0.49, "size": 5.0, "matched": 0.0, "status": "LIVE"}})
    strat.monitor_service.resting_order_executor = executor
    _feed(strat, START - 2000, START + 120)

    async def run():
        books.apply(_book("UP", 0.48, 0.51, bid_size=50.0, ask_size=50.0))
        clock[0] = START + 100.2
        await _turn(strat, START + 100.2)
        window = strat._windows[("s1", "c")]
        clock[0] = END - 600
        await _turn(strat, END - 600)
        return window

    window = asyncio.run(run())
    assert executor.calls[:3] == [("read", "old-up"), ("read", "old-dn"), ("cancel", "old-dn")]
    assert window.filled("U") == 5.0
    assert not [c for c in executor.calls if c[0] == "place" and c[1] == "u1"]      # Up has its fill: no new bid
    booked_rows = {c[1]: c[2] for c in executor.calls if c[0] == "book"}
    assert booked_rows["u1"] == (("old-up", 5.0, 0.48),)                            # the fill is booked
    recover = [row for event, mode, row in events if event == "recover"]
    assert {(r["tok"], r["status"], r["cancelled"]) for r in recover} == {("U", "MATCHED", False),
                                                                         ("D", "LIVE", True)}


def test_a_window_that_cannot_read_the_old_bid_quotes_nothing(monkeypatch):
    strat, books, _, booked, events, clock = _setup(monkeypatch, live=True)
    strat.monitor_service.active_orders["c"]["UP"][0]["polymarket_order_id"] = "old-up"
    executor = _RecoverExecutor({})
    strat.monitor_service.resting_order_executor = executor
    monkeypatch.setattr(LabStrategy, "RECOVER_TRIES", 2)
    _feed(strat, START - 2000, START + 40)

    async def run():
        books.apply(_book("UP", 0.48, 0.51, bid_size=50.0, ask_size=50.0))
        for t in (30.2, 30.3, 30.8, 31.4):
            clock[0] = START + t
            await _turn(strat, START + t)
        return strat._windows[("s1", "c")]

    window = asyncio.run(run())
    assert window.state["recover_failed"] and window.placements == []
    assert not window.state.get("recovered")                # read again later, so a fill is still booked
    assert [c for c in executor.calls if c[0] in ("read", "cancel")] == [
        ("read", "old-up"), ("read", "old-up"), ("cancel", "old-up")]     # the unread bid is cancelled by id
    assert not [c for c in executor.calls if c[0] == "place"]


def test_a_bid_read_after_the_failed_reads_is_booked_at_the_close(monkeypatch):
    strat, books, _, booked, events, clock = _setup(monkeypatch, live=True)
    strat.monitor_service.active_orders["c"]["UP"][0]["polymarket_order_id"] = "old-up"
    monkeypatch.setattr(LabStrategy, "_gold_settle_later", lambda self, window: None)
    executor = _RecoverExecutor({})
    strat.monitor_service.resting_order_executor = executor
    monkeypatch.setattr(LabStrategy, "RECOVER_TRIES", 2)
    _feed(strat, START - 2000, START + 120)

    async def run():
        books.apply(_book("UP", 0.48, 0.51, bid_size=50.0, ask_size=50.0))
        for t in (30.2, 30.8):
            clock[0] = START + t
            await _turn(strat, START + t)
        window = strat._windows[("s1", "c")]
        assert window.state["recover_failed"]
        executor.records["old-up"] = {"price": 0.48, "size": 5.0, "matched": 2.0, "status": "CANCELED"}
        for t in (33.0, 36.0):
            clock[0] = START + t
            await _turn(strat, START + t)
        assert window.state.get("recovered") and window.filled("U") == 2.0
        clock[0] = END - 600
        await _turn(strat, END - 600)
        return window

    window = asyncio.run(run())
    booked_rows = {c[1]: c[2] for c in executor.calls if c[0] == "book"}
    assert booked_rows["u1"] == (("old-up", 2.0, 0.48),)
    assert not [c for c in executor.calls if c[0] == "place"]       # the window still quotes nothing


def test_a_restart_after_the_stop_reads_the_old_bid_before_the_close(monkeypatch):
    strat, books, _, booked, events, clock = _setup(monkeypatch, live=True)
    strat.monitor_service.active_orders["c"]["UP"][0]["polymarket_order_id"] = "old-up"
    monkeypatch.setattr(LabStrategy, "_gold_settle_later", lambda self, window: None)
    executor = _RecoverExecutor({})
    strat.monitor_service.resting_order_executor = executor
    _feed(strat, START - 2000, START + 120)
    first = END - 500                       # the process starts 100 s after the rule's stop

    async def run():
        books.apply(_book("UP", 0.48, 0.51, bid_size=50.0, ask_size=50.0))
        clock[0] = first
        await _turn(strat, first)            # the read fails: the window waits
        window = strat._windows[("s1", "c")]
        assert not window.done
        executor.records["old-up"] = {"price": 0.48, "size": 5.0, "matched": 5.0, "status": "MATCHED"}
        clock[0] = first + 1.0
        await _turn(strat, first + 1.0)
        return window

    window = asyncio.run(run())
    assert window.done and window.filled("U") == 5.0
    booked_rows = {c[1]: c[2] for c in executor.calls if c[0] == "book"}
    assert booked_rows["u1"] == (("old-up", 5.0, 0.48),)


def test_the_close_gives_up_on_an_unread_old_bid_after_its_wait_and_cancels_it(monkeypatch):
    strat, books, _, booked, events, clock = _setup(monkeypatch, live=True)
    strat.monitor_service.active_orders["c"]["UP"][0]["polymarket_order_id"] = "old-up"
    monkeypatch.setattr(LabStrategy, "_gold_settle_later", lambda self, window: None)
    executor = _RecoverExecutor({})
    strat.monitor_service.resting_order_executor = executor
    _feed(strat, START - 2000, START + 120)
    first = END - 500

    async def run():
        books.apply(_book("UP", 0.48, 0.51, bid_size=50.0, ask_size=50.0))
        for dt in (0.0, 5.0, LabStrategy.LIVE_CLOSE_WAIT_S + 0.5):
            clock[0] = first + dt
            await _turn(strat, first + dt)
        return strat._windows.get(("s1", "c"))

    window = asyncio.run(run())
    assert window is None or window.done
    assert ("cancel", "old-up") in executor.calls
    recover = [row for event, mode, row in events if event == "recover"]
    assert "unbooked" in {r["status"] for r in recover}


def test_the_twin_holds_when_live_holds_and_subtracts_the_live_bids(monkeypatch):
    strat, books, executor, booked, events, clock = _setup(monkeypatch)
    live_rows = {
        "U": {"id": "lu", "outcome": "up", "token_id": "UP", "status": "started", "strat_id": "s0",
              "strat_name": "xau_lab_goldmk_15m", "order_size_usdc": 5.0, "live_trading": True, "market_slug": SLUG,
              "expires_at": datetime.fromtimestamp(END, timezone.utc)},
    }
    live_rows["D"] = dict(live_rows["U"], id="ld", outcome="down", token_id="DN")
    sibling = strat._make_window(START, END, "xau", live_rows)
    sibling.resting["U"] = gm_placement = __import__(
        "_workers.services.strategies.resting_maker_strategy", fromlist=["Placement"]).Placement(
        key="live-9", tok="U", price=0.48, shares=5.0)
    sibling.state["settle_hold"] = True
    strat._windows[("s0", "c")] = sibling
    _feed(strat, START - 2000, START + 40)

    async def run():
        books.link_pair("UP", "DN")                                          # as _new_window does
        books.apply(_book("UP", 0.48, 0.51, bid_size=5.0, ask_size=50.0))     # only the live bid at 0.48
        clock[0] = START + 30.2
        await strat._maker_step(twin, "tick", executor)
        held = dict(twin.resting)
        sibling.state["settle_hold"] = False
        clock[0] = START + 30.4
        twin.clock = START + 30.4
        await strat._maker_step(twin, "tick", executor)
        return held

    twin = strat._make_window(START, END, "xau", {
        "U": strat.monitor_service.active_orders["c"]["UP"][0], "D": strat.monitor_service.active_orders["c"]["DN"][0]})
    twin.clock = START + 30.2
    strat.PAPER_ORDER_DELAYS = False
    held = asyncio.run(run())
    assert held == {} and twin.state["gold"]["side"].get("U") == "no_bid"
    assert "U" not in twin.resting and twin.resting["D"].price == 0.49          # Up: only the live bid at 0.48
    assert twin.state["sibling_resting"] == {"U": (0.48, 5.0)} and gm_placement.key == "live-9"


def test_the_live_settle_hold_is_read_in_the_background(monkeypatch):
    strat, books, executor, booked, events, clock = _setup(monkeypatch, live=True)
    counts = [1]
    executor.ended_unsettled_positions = lambda strat_id: counts[0]
    window = SimpleNamespace(rows={"U": {"strat_id": "s1"}})

    async def run():
        first = strat._gold_hold(window, executor)            # nothing read yet: hold
        await asyncio.gather(*list(strat._tasks))
        second = strat._gold_hold(window, executor)
        counts[0] = 0
        clock[0] = START + strat.GOLD_HOLD_CHECK_S
        third = strat._gold_hold(window, executor)            # read again in the background, the old value now
        await asyncio.gather(*list(strat._tasks))
        return first, second, third, strat._gold_hold(window, executor)

    assert asyncio.run(run()) == (True, True, True, False)


def test_a_quote_that_raises_cancels_every_bid(monkeypatch):
    strat, books, executor, booked, events, clock = _setup(monkeypatch)
    _feed(strat, START - 2000, START + 40)
    strat.PAPER_ORDER_DELAYS = False

    async def run():
        books.apply(_book("UP", 0.48, 0.51, bid_size=50.0, ask_size=50.0))
        clock[0] = START + 30.2
        await _turn(strat, START + 30.2)
        window = strat._windows[("s1", "c")]
        before = set(window.resting)

        def boom(v):
            raise RuntimeError("rule error")

        window.maker = dataclasses.replace(window.maker, quote=boom)
        clock[0] = START + 30.4
        await _turn(strat, START + 30.4)
        return before, window

    before, window = asyncio.run(run())
    assert before == {"U", "D"} and window.resting == {}
    assert {row["reason"] for event, mode, row in events if event == "unquote"} == {"error"}


def test_the_twin_keeps_the_live_guards(monkeypatch):
    strat, books, executor, booked, events, clock = _setup(monkeypatch)
    _feed(strat, START - 2000, START + 40)
    strat.PAPER_ORDER_DELAYS = False

    async def run():
        books.apply(_book("UP", 0.48, 0.51, bid_size=50.0, ask_size=50.0))
        clock[0] = START + 30.2
        await on_first_turn()
        return strat._windows[("s1", "c")]

    async def on_first_turn():
        await strat.on_clock(START + 30.2)                     # makes the window
        window = strat._windows[("s1", "c")]
        await asyncio.gather(*list(strat._tasks))
        window.resting.clear()
        window.state["live_fails"] = strat.LIVE_MAX_FAILS       # as live after 5 refused posts
        clock[0] = START + 30.4
        await _turn(strat, START + 30.4)

    window = asyncio.run(run())
    assert window.resting == {} and "refused" in window.state["live_guard"]


def test_fill_time_is_the_print_time_live_and_paper(monkeypatch):
    strat, books, executor, booked, events, clock = _setup(monkeypatch, live=True)
    _feed(strat, START - 2000, START + 40)
    window = strat._make_window(START, END, "xau", {"U": strat.monitor_service.active_orders["c"]["UP"][0],
                                                    "D": strat.monitor_service.active_orders["c"]["DN"][0]})
    from _workers.services.strategies.resting_maker_strategy import Placement
    placement = Placement(key="live-1", tok="U", price=0.48, shares=5.0, filled=5.0)
    mono = [1000.0]
    books.clock = lambda: mono[0]
    books.link_pair("UP", "DN")
    books.note_trade({"asset_id": "UP", "side": "SELL", "price": 0.48, "size": 10.0})     # at clock 1000.0
    mono[0] = 1000.4
    books.note_trade({"asset_id": "DN", "side": "BUY", "price": 0.52, "size": 3.0})       # mirrored, at 1000.4
    mono[0] = 1000.7
    assert strat._fill_time(window, placement, START + 31.0) == (pytest.approx(START + 30.7), "print")
    mono[0] = 1003.0                                                                       # both prints too old
    assert strat._fill_time(window, placement, START + 33.3) == (START + 33.3, "seen")
    paper = strat._make_window(START, END, "xau", {
        "U": dict(strat.monitor_service.active_orders["c"]["UP"][0], live_trading=False),
        "D": dict(strat.monitor_service.active_orders["c"]["DN"][0], live_trading=False)})
    executor._resting_first_fill_at["paper-u1-1"] = datetime.fromtimestamp(START + 30.25, timezone.utc)
    ppl = Placement(key="paper-u1-1", tok="U", price=0.48, shares=5.0, filled=5.0)
    assert strat._fill_time(paper, ppl, START + 30.5) == (pytest.approx(START + 30.25), "paper_print")


def test_queue_estimate_starts_when_the_book_shows_our_bid_and_skips_a_missing_level(monkeypatch):
    strat, books, executor, booked, events, clock = _setup(monkeypatch, live=True)
    window = strat._make_window(START, END, "xau", {"U": strat.monitor_service.active_orders["c"]["UP"][0],
                                                    "D": strat.monitor_service.active_orders["c"]["DN"][0]})
    from _workers.services.strategies.resting_maker_strategy import Placement
    placement = Placement(key="live-1", tok="U", price=0.48, shares=5.0)
    books.apply(_book("UP", 0.48, 0.51, bid_size=3.0))           # our bid is not in the book yet
    strat._queue_estimate(window, "U", placement)
    books.apply(_book("UP", 0.48, 0.51, bid_size=40.0))
    strat._queue_estimate(window, "U", placement)
    books.apply(_book("UP", 0.47, 0.51, bid_size=40.0))          # the 0.48 level is gone (a resync)
    strat._queue_estimate(window, "U", placement)
    books.apply(_book("UP", 0.48, 0.51, bid_size=20.0))
    strat._queue_estimate(window, "U", placement)
    lines = [(r["level_shown"], r["shown_ours"], r["ahead_max"]) for e, m, r in events if e == "queue_est"]
    assert lines == [(3.0, False, None), (40.0, True, 35.0), (0.0, True, 35.0), (20.0, True, 15.0)]


def test_settle_notes_the_outcome_for_the_stop_check(monkeypatch):
    strat, books, executor, booked, events, clock = _setup(monkeypatch)
    strat.polymarket_api = SimpleNamespace(
        get_event_by_slug=lambda slug, timeout: {"eventMetadata": {"priceToBeat": K, "finalPrice": K * 0.9999}})
    clock[0] = END + 100
    window = SimpleNamespace(rows={"U": {"market_slug": SLUG, "strat_id": "s1", "id": "u1", "token_id": "UP"},
                                   "D": {"market_slug": SLUG, "strat_id": "s1", "id": "d1", "token_id": "DN"}},
                             end=END, live=True, rule="goldmk")
    asyncio.run(strat._gold_settle(window, [("U", 0.48, 5.0, "k1")]))
    assert executor._settled_tokens == {"UP": 0.0, "DN": 1.0}
    assert strat._strike_pool is None and strat._gold_settle_pool is not None     # its own pool


def test_the_gold_paper_delay_reads_the_futures_move(monkeypatch):
    strat, books, executor, booked, events, clock = _setup(monkeypatch)
    _feed(strat, START - 2000, START + 40)
    seen = []
    strat.PAPER_ORDER_DELAYS = True
    monkeypatch.setattr(asyncio, "sleep", lambda s: asyncio.get_event_loop().create_future() if False else _noop())
    clock[0] = START + 30.6
    window = SimpleNamespace(coin="xau")
    asyncio.run(strat._paper_delay(lambda move_bp=None, rule=None: seen.append(move_bp) or 0.0, window))
    assert seen == [pytest.approx(0.0)]


async def _noop():
    return None
