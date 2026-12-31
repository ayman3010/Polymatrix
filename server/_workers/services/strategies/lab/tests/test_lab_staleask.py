"""The stale-ask taker inside the lab strategy: the Binance hook, the 5c event, the delayed paper fill, the live
send at the decision and the log."""
import asyncio
import pytest
import json
import os
import sys
import time
from types import SimpleNamespace

SERVER_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), *[".."] * 5))
if SERVER_DIR not in sys.path:
    sys.path.insert(0, SERVER_DIR)

from _workers.services.strategies.lab import rules, stale_ask  # noqa: E402
from _workers.services.strategies.lab.signals import Signals  # noqa: E402
from _workers.services.strategies.lab.tests.test_lab import _book, _chainlink, _setup, _turn  # noqa: E402


def _prepare(monkeypatch, tmp_path, live=False, name="btc_lab_staleask_5m"):
    log = tmp_path / "stale.jsonl"
    monkeypatch.setenv(stale_ask.LOG_PATH_ENV, str(log))
    monkeypatch.setattr(stale_ask, "ORDER_LEG_S", 0.01)
    monkeypatch.setattr(stale_ask, "EXCHANGE_DELAY_S", 0.0)
    monkeypatch.setattr(stale_ask, "HOLD_SAMPLES_MS", (0,))
    monkeypatch.setattr(stale_ask, "HOLD_BUCKETS_MS", ())          # no activity tables: every draw is HOLD_SAMPLES_MS
    strat, books, _, _, taken, start, end = _setup(name, live=live)
    now = end - 30
    strat._now = lambda: now
    _chainlink(strat.signals, "btc", range(start - 400, end - 36), lambda s: 60000 + (s % 2), twap=lambda s: 60000.5)
    return strat, books, taken, log, start, end, now


def _update(t, price, event_lag_ms=100):
    return {"symbol": "btcusdt", "stream": "spot", "source": "binance", "value": price,
            "timestamp": int(t * 1000) - event_lag_ms, "received_timestamp": int(t * 1000),
            "raw": {"T": int(t * 1000) - event_lag_ms, "s": "BTCUSDT", "p": str(price)}}


def _flat_then_jump(strat, now, final_price, base=60000.0):
    """Flat Binance trades up to `now` (the last 4 s go through the hook), then one trade at `final_price`.

    The Chainlink reports stop 5 s before `now`, so the fair value moves only with the Binance price."""
    for k in range(224):
        strat.signals.record("btc", _update(now - 60 + k * 0.25, base))
    for k in range(16):
        strat.record_crypto_price(_update(now - 4 + k * 0.25, base))
    strat.record_crypto_price(_update(now, final_price))


async def _feed(strat, now, final_price, base=60000.0):
    _flat_then_jump(strat, now, final_price, base)
    await asyncio.sleep(0.1)
    await asyncio.gather(*[t for t in strat._tasks])


def _records(log):
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


def test_rule_is_registered_and_never_decides_on_the_clock():
    rule = rules.TAKER_RULES["staleask"]
    assert rule.decide(object()) is None
    assert rules.rule_name("btc_lab_staleask_5m", "_lab_") == "staleask"


def test_up_jump_buys_the_stale_up_ask_after_the_delay(monkeypatch, tmp_path):
    strat, books, taken, log, start, end, now = _prepare(monkeypatch, tmp_path)

    async def run():
        books.apply(_book("UP", 0.59, 0.60))              # Up ask 0.60 while the fair value jumps to about 0.86
        await _turn(strat, now)                           # creates the window
        await _feed(strat, now, 60000.0 * 1.00005)

    asyncio.run(run())
    rec = _records(log)
    assert len(rec) == 1 and rec[0]["status"] == "sent" and rec[0]["side"] == "U"
    assert rec[0]["feed"] == "direct" and rec[0]["row_id"] == "u1"
    assert rec[0]["fair"] > 0.8 and rec[0]["fair"] - rec[0]["fair_before"] >= 0.05
    assert rec[0]["l_ms"] == 100.0 and rec[0]["feed_age_ms"] == 100.0       # event 100 ms before our receive
    assert rec[0]["ask_at_decision"] == 0.60 and rec[0]["sim_shares"] > 8
    assert rec[0]["fill_ms"] is not None and rec[0]["planned_fill_ms"] > rec[0]["decision_ms"]
    assert [(oid, price) for oid, price, _ in taken] == [("u1", rec[0]["limit"])]
    assert taken[0][2]["best_ask"] == 0.60


def test_down_jump_buys_the_down_side(monkeypatch, tmp_path):
    strat, books, taken, log, start, end, now = _prepare(monkeypatch, tmp_path)

    async def run():
        books.apply(_book("UP", 0.40, 0.41))              # Down ask is 0.60
        await _turn(strat, now)
        await _feed(strat, now, 60000.0 * (1 - 0.00005))

    asyncio.run(run())
    rec = _records(log)
    assert [r["side"] for r in rec] == ["D"] and rec[0]["status"] == "sent"
    assert rec[0]["ask_at_decision"] == 0.60
    assert [oid for oid, _, _ in taken] == ["d1"]


def test_no_stale_ask_is_logged_and_nothing_is_bought(monkeypatch, tmp_path):
    strat, books, taken, log, start, end, now = _prepare(monkeypatch, tmp_path)

    async def run():
        books.apply(_book("UP", 0.89, 0.90))              # the book already moved past fair - 3c
        await _turn(strat, now)
        await _feed(strat, now, 60000.0 * 1.00005)

    asyncio.run(run())
    rec = _records(log)
    assert [r["status"] for r in rec] == ["no_stale_ask"] and rec[0]["ask_at_decision"] == 0.90
    assert taken == []


def test_min_gap_cents_skips_a_stale_ask_too_near_the_fair_value(monkeypatch, tmp_path):
    """min_gap_cents 12: an ask 7c under fair is logged as small_gap and not bought; a 26c gap is bought."""
    strat, books, taken, log, start, end, now = _prepare(monkeypatch, tmp_path)
    for side in ("UP", "DN"):
        for row in strat.monitor_service.active_orders["c"][side]:
            row["updown_parameters"] = {"min_gap_cents": 12}

    async def run():
        books.apply(_book("UP", 0.78, 0.79))              # fair about 0.86: a 7c gap
        await _turn(strat, now)
        await _feed(strat, now, 60000.0 * 1.00005)
        books.apply(_book("UP", 0.59, 0.60))              # a 26c gap
        strat._now = lambda: now + 3
        await _feed(strat, now + 3, 60000.0 * 1.00010)

    asyncio.run(run())
    rec = _records(log)
    assert [r["status"] for r in rec] == ["small_gap", "sent"] and rec[0]["ask_at_decision"] == 0.79
    assert rec[0]["min_gap"] == 0.12 and rec[1]["min_gap"] == 0.12
    assert rec[0]["fair"] - 0.79 < 0.12 <= rec[1]["fair"] - 0.60
    assert [oid for oid, _, _ in taken] == ["u1"]


def test_min_gap_pct_buys_a_cheap_ask_whose_gap_is_under_min_gap_cents(monkeypatch, tmp_path):
    """min_gap_cents 15 or min_gap_pct 30: a 7c gap is too small on a 79c ask (9%) and passes on a 10c ask (70%)."""
    assert stale_ask.gap_too_small(0.86, 0.79, 0.15, 0.30)
    assert not stale_ask.gap_too_small(0.17, 0.10, 0.15, 0.30)       # 7c under 15c, but 70% of the ask
    assert not stale_ask.gap_too_small(0.80, 0.60, 0.15, 0.30)       # 20c: the gap in price passes
    assert stale_ask.gap_too_small(0.12, 0.10, 0.0, 0.30)            # pct alone: 20% of the ask
    assert not stale_ask.gap_too_small(0.81, 0.79, 0.0, 0.0)         # no gap setting
    assert stale_ask.min_gap_pct_for({"min_gap_pct": 30}) == 0.30 and stale_ask.min_gap_pct_for({}) == 0.0
    strat, books, taken, log, start, end, now = _prepare(monkeypatch, tmp_path)
    _set_params(strat, min_gap_cents=15, min_gap_pct=30)

    async def run():
        books.apply(_book("UP", 0.78, 0.79))              # fair about 0.86: a 7c gap, 9% of the ask
        await _turn(strat, now)
        await _feed(strat, now, 60000.0 * 1.00005)

    asyncio.run(run())
    rec = _records(log)
    assert [r["status"] for r in rec] == ["small_gap"] and rec[0]["min_gap_pct"] == 0.30
    assert taken == []


def test_max_ask_cents_buys_a_cheap_stale_ask_and_skips_one_above_the_cap(monkeypatch, tmp_path):
    """max_ask_cents 69 (the cheap side): a 0.79 ask under a fair value of about 0.86 gets no order; a 0.60 ask is
    bought with the limit at the cap 0.69, not at fair. Bad and missing caps mean no cap."""
    assert stale_ask.max_ask_for({"max_ask_cents": 69}) == 0.69 and stale_ask.max_ask_for({}) is None
    assert stale_ask.max_ask_for({"max_ask_cents": 0}) is None and stale_ask.max_ask_for({"max_ask_cents": 150}) == 0.99
    assert stale_ask.capped_limit(0.83, {"max_ask_cents": 69}) == 0.69 and stale_ask.capped_limit(0.50, {"max_ask_cents": 69}) == 0.50
    assert stale_ask.capped_limit(0.83, None) == 0.83
    strat, books, taken, log, start, end, now = _prepare(monkeypatch, tmp_path)
    _set_params(strat, max_ask_cents=69)

    async def run():
        books.apply(_book("UP", 0.78, 0.79))
        await _turn(strat, now)
        await _feed(strat, now, 60000.0 * 1.00005)
        books.apply(_book("UP", 0.59, 0.60))
        strat._now = lambda: now + 3
        await _feed(strat, now + 3, 60000.0 * 1.00010)

    asyncio.run(run())
    rec = _records(log)
    assert [r["status"] for r in rec] == ["no_stale_ask", "sent"]
    assert rec[0]["limit"] == 0.69 and rec[1]["limit"] == 0.69 and rec[1]["fair"] > 0.69
    assert [(oid, price) for oid, price, _ in taken] == [("u1", 0.69)]


def _price_changes(asset, *levels):
    """A market-channel price_change event with one entry per (side, price, size)."""
    return {"event_type": "price_change", "market": "0xm", "price_changes": [
        {"asset_id": asset, "side": side, "price": str(price), "size": str(size)} for side, price, size in levels]}


def _set_params(strat, **params):
    for side in ("UP", "DN"):
        for row in strat.monitor_service.active_orders["c"][side]:
            row["updown_parameters"] = dict(params)


def test_min_ask_age_s_skips_a_fresh_ask_and_buys_one_that_has_rested(monkeypatch, tmp_path):
    """min_ask_age_s 1: the best ask level 0.3 s old at the decision is logged as fresh_ask and not bought; 2 s
    later (a snapshot in between keeps its age) the same level is bought, and the line says how old it was."""
    strat, books, taken, log, start, end, now = _prepare(monkeypatch, tmp_path)
    clock = [1000.0]
    books.clock = lambda: clock[0]
    _set_params(strat, min_ask_age_s=1)

    async def run():
        books.apply(_book("UP", 0.59, 0.60))
        await _turn(strat, now)
        clock[0] = 1000.3
        await _feed(strat, now, 60000.0 * 1.00005)
        books.apply(_book("UP", 0.59, 0.60))              # the channel sends a snapshot after every trade
        clock[0] = 1001.8
        books.apply(_price_changes("UP", ("BUY", 0.58, 50)))  # a bid moves: the book is alive, the ask rests on
        clock[0] = 1002.3
        strat._now = lambda: now + 3
        await _feed(strat, now + 3, 60000.0 * 1.00010)

    asyncio.run(run())
    rec = _records(log)
    assert [r["status"] for r in rec] == ["fresh_ask", "sent"]
    assert rec[0]["ask_age_ms"] == pytest.approx(300.0, abs=0.1) and rec[1]["ask_age_ms"] == pytest.approx(2300.0, abs=0.1)
    assert rec[0]["min_ask_age"] == 1 and rec[0]["ask_at_decision"] == 0.60
    assert [oid for oid, _, _ in taken] == ["u1"]


def test_vol_scale_widens_the_fair_and_the_line_says_so(monkeypatch, tmp_path):
    """vol_scale 1.4: the same Binance jump gives a fair value nearer 50c than with the volatility as measured, the
    detector and the decision use that fair, and the log line carries the factor. No setting: factor 1."""
    fairs = {}
    for scale in (None, 1.4):
        (tmp_path / str(scale)).mkdir()
        strat, books, taken, log, start, end, now = _prepare(monkeypatch, tmp_path / str(scale))
        if scale is not None:
            _set_params(strat, vol_scale=scale)
        seen = []
        real = strat.signals.fair_up

        def spy(*args, real=real, seen=seen, **kwargs):
            seen.append(kwargs.get("vol_scale"))
            return real(*args, **kwargs)

        strat.signals.fair_up = spy

        async def run():
            books.apply(_book("UP", 0.59, 0.60))
            await _turn(strat, now)
            await _feed(strat, now, 60000.0 * 1.00005)

        asyncio.run(run())
        rec = _records(log)
        assert rec and set(seen) == {1.0 if scale is None else 1.4}
        assert rec[0]["vol_scale"] == (1.0 if scale is None else 1.4)
        fairs[scale] = rec[0]["fair"]
    assert 0.5 < fairs[1.4] < fairs[None]


def test_min_book_events_skips_a_quiet_book_and_the_line_counts_the_changes(monkeypatch, tmp_path):
    """min_book_events 3: no level change in the last 0.5 s is logged as quiet_book; three changes get the order."""
    strat, books, taken, log, start, end, now = _prepare(monkeypatch, tmp_path)
    clock = [1000.0]
    books.clock = lambda: clock[0]
    _set_params(strat, min_book_events=3)

    async def run():
        books.apply(_book("UP", 0.59, 0.60))
        await _turn(strat, now)
        clock[0] = 1001.0
        await _feed(strat, now, 60000.0 * 1.00005)
        clock[0] = 1003.8
        books.apply(_price_changes("UP", ("BUY", 0.58, 50), ("BUY", 0.57, 20), ("SELL", 0.61, 30)))
        clock[0] = 1004.0
        strat._now = lambda: now + 3
        await _feed(strat, now + 3, 60000.0 * 1.00010)

    asyncio.run(run())
    rec = _records(log)
    assert [r["status"] for r in rec] == ["quiet_book", "sent"] and [r["book_events"] for r in rec] == [0, 3]
    assert rec[0]["min_book_events"] == 3
    assert [oid for oid, _, _ in taken] == ["u1"]


def test_live_applies_the_two_filters_before_the_post_and_draws_no_hold(monkeypatch, tmp_path):
    """A live bot with the filters set logs fresh_ask / quiet_book and posts nothing, the side stays free; a live
    send carries the age and the count but no paper hold."""
    strat, books, taken, log, start, end, now = _prepare(monkeypatch, tmp_path, live=True)
    clock = [1000.0]
    books.clock = lambda: clock[0]
    _set_params(strat, min_ask_age_s=1, min_book_events=2)

    async def run():
        books.apply(_book("UP", 0.59, 0.60))
        await _turn(strat, now)
        clock[0] = 1000.3                                     # a fresh ask, no changes
        await _feed(strat, now, 60000.0 * 1.00005)
        clock[0] = 1001.4
        books.apply(_price_changes("UP", ("BUY", 0.58, 50)))  # a bid moves 0.6 s before: alive, but quiet in 0.5 s
        clock[0] = 1002.0                                     # an old ask, still a quiet book
        strat._now = lambda: now + 3
        await _feed(strat, now + 3, 60000.0 * 1.00010)
        books.apply(_price_changes("UP", ("BUY", 0.58, 50), ("BUY", 0.57, 20)))
        strat._now = lambda: now + 6                          # an old ask and a busy book: the FAK goes out
        await _feed(strat, now + 6, 60000.0 * 1.00015)

    asyncio.run(run())
    rec = _records(log)
    assert [r["status"] for r in rec] == ["fresh_ask", "quiet_book", "sent"]
    assert [r["mode"] for r in rec] == ["live"] * 3 and [oid for oid, _, _ in taken] == ["u1"]
    assert [r["book_events"] for r in rec] == [0, 0, 2] and rec[2]["ask_age_ms"] == pytest.approx(2000.0, abs=0.1)
    assert all(r["hold_ms"] is None and r["hold_bucket"] is None for r in rec)
    # The second and third decisions prove the side was free again after each refusal.


def test_a_frozen_book_or_a_dead_stream_refuses_the_decision_and_the_side_stays_free(monkeypatch, tmp_path):
    """The market's last book message is older than BOOK_MAX_AGE_S (5 s), or the market stream is down: the decision is
    logged as stale_book with the book's age and no order goes out (10-28 05:31: the socket closed with code 1011,
    the bot kept its book for 14 s and paid 0.51 for an ask it saw at 0.26). A fresh book sends again."""
    strat, books, taken, log, start, end, now = _prepare(monkeypatch, tmp_path, live=True)
    clock = [1000.0]
    books.clock = lambda: clock[0]
    stream = strat.monitor_service.websocket_service

    async def run():
        books.apply(_book("UP", 0.59, 0.60))
        await _turn(strat, now)
        clock[0] = 1005.5                                     # no book message for 5.5 s
        await _feed(strat, now, 60000.0 * 1.00005)
        books.apply(_price_changes("UP", ("BUY", 0.58, 50)))  # a message 0.1 s ago, but the stream is down
        clock[0] = 1005.6
        stream.is_connected = False
        strat._now = lambda: now + 3
        await _feed(strat, now + 3, 60000.0 * 1.00010)
        stream.is_connected = True                            # a quiet book, 4.9 s old, and the stream is up
        clock[0] = 1010.4
        strat._now = lambda: now + 6
        await _feed(strat, now + 6, 60000.0 * 1.00015)

    asyncio.run(run())
    rec = _records(log)
    assert [r["status"] for r in rec] == ["stale_book", "stale_book", "sent"]
    assert [r["book_age_ms"] for r in rec] == [5500.0, 100.0, 4900.0]
    assert [r["ask_at_decision"] for r in rec] == [0.60, 0.60, 0.60]
    assert [oid for oid, _, _ in taken] == ["u1"]
    assert rec[2]["book_events"] == 0 and rec[2]["execution"]["decision_mid"] is not None


def test_a_paper_bot_refuses_a_frozen_book_too(monkeypatch, tmp_path):
    strat, books, taken, log, start, end, now = _prepare(monkeypatch, tmp_path)
    clock = [1000.0]
    books.clock = lambda: clock[0]

    async def run():
        books.apply(_book("UP", 0.59, 0.60))
        await _turn(strat, now)
        clock[0] = 1000.0 + stale_ask.BOOK_MAX_AGE_S + 0.01
        await _feed(strat, now, 60000.0 * 1.00005)

    asyncio.run(run())
    rec = _records(log)
    assert [r["status"] for r in rec] == ["stale_book"] and rec[0]["mode"] == "paper"
    assert rec[0]["sim_shares"] == 0 and taken == []
    assert "U" not in strat._windows[("s1", "c")].state.get("stale_sides", set())


def test_paper_draws_its_hold_from_the_activity_bucket(monkeypatch, tmp_path):
    """With calibrated tables, a decision after a quiet half second draws from the quiet bucket, a busy one from
    the busy bucket; the line names the bucket. With no tables every decision draws from HOLD_SAMPLES_MS."""
    monkeypatch.setattr(stale_ask, "HOLD_BUCKET_EDGES", (2, 5))
    monkeypatch.setattr(stale_ask, "HOLD_BUCKETS_MS", ((900,), (300,), (200,)))
    assert [stale_ask.hold_bucket(n) for n in (0, 1, 2, 4, 5, 9)] == [0, 0, 1, 1, 2, 2]
    assert stale_ask.hold_bucket(None) is None
    assert stale_ask.hold_ms("btc-updown-5m-1", "U", 1.0, 0) == 900
    assert stale_ask.hold_ms("btc-updown-5m-1", "U", 1.0, 7) == 200
    assert stale_ask.hold_ms("btc-updown-4h-1", "U", 1.0, 0) == 0
    monkeypatch.setattr(stale_ask, "HOLD_SAMPLES_MS", (40,))
    assert stale_ask.hold_ms("btc-updown-5m-1", "U", 1.0) == 40
    monkeypatch.setattr(stale_ask, "HOLD_BUCKETS_MS", ())          # not calibrated: the count is ignored
    assert stale_ask.hold_bucket(7) is None and stale_ask.hold_ms("btc-updown-5m-1", "U", 1.0, 7) == 40

    strat, books, taken, log, start, end, now = _prepare(monkeypatch, tmp_path)
    monkeypatch.setattr(stale_ask, "HOLD_BUCKET_EDGES", (2,))
    monkeypatch.setattr(stale_ask, "HOLD_BUCKETS_MS", ((60,), (10,)))
    clock = [1000.0]
    books.clock = lambda: clock[0]

    async def run():
        books.apply(_book("UP", 0.59, 0.60))
        await _turn(strat, now)
        books.apply(_price_changes("UP", ("BUY", 0.58, 50), ("BUY", 0.57, 20), ("SELL", 0.61, 30)))
        await _feed(strat, now, 60000.0 * 1.00005)

    asyncio.run(run())
    rec = _records(log)
    assert len(rec) == 1 and rec[0]["status"] == "sent"
    assert rec[0]["book_events"] == 3 and rec[0]["hold_bucket"] == 1 and rec[0]["hold_ms"] == 10
    assert rec[0]["planned_fill_ms"] - rec[0]["decision_ms"] == pytest.approx(20.0, abs=0.01)


def test_a_decision_stopped_at_the_decision_logs_the_book_of_the_fill_time(monkeypatch, tmp_path):
    """No order and the side stays free; the line holds the book 162 ms later, to test a looser limit."""
    strat, books, taken, log, start, end, now = _prepare(monkeypatch, tmp_path)
    monkeypatch.setattr(stale_ask, "ORDER_LEG_S", 0.05)

    async def run():
        books.apply(_book("UP", 0.89, 0.90))              # above fair - 3c at the decision
        await _turn(strat, now)
        _flat_then_jump(strat, now, 60000.0 * 1.00005)
        assert _records(log) == []                        # the line waits for the book of the fill time
        books.apply(_book("UP", 0.86, 0.87))
        await asyncio.sleep(0.15)
        await asyncio.gather(*[t for t in strat._tasks])
        return strat._windows[("s1", "c")]

    window = asyncio.run(run())
    rec = _records(log)
    assert [r["status"] for r in rec] == ["no_stale_ask"] and rec[0]["ask_at_decision"] == 0.90
    assert rec[0]["book_at_shadow"] == [[0.87, 100.0]] and rec[0]["shadow_sim_shares"] == 0
    assert rec[0]["fill_ms"] is None and rec[0]["book_at_fill"] == []
    assert taken == [] and "U" not in window.state.get("stale_sides", set())


def test_ask_that_leaves_during_the_delay_is_not_bought(monkeypatch, tmp_path):
    strat, books, taken, log, start, end, now = _prepare(monkeypatch, tmp_path)
    monkeypatch.setattr(stale_ask, "ORDER_LEG_S", 0.05)

    async def run():
        books.apply(_book("UP", 0.59, 0.60))
        await _turn(strat, now)
        _flat_then_jump(strat, now, 60000.0 * 1.00005)
        books.apply(_book("UP", 0.89, 0.90))              # a faster taker takes the stale ask first
        await asyncio.sleep(0.15)
        await asyncio.gather(*[t for t in strat._tasks])

    asyncio.run(run())
    rec = _records(log)
    assert [r["status"] for r in rec] == ["no_stale_ask"] and rec[0]["sim_shares"] == 0
    assert rec[0]["ask_at_decision"] == 0.60 and rec[0]["book_at_fill"][0][0] == 0.90
    assert taken == []


def test_one_fill_per_side_and_window(monkeypatch, tmp_path):
    strat, books, taken, log, start, end, now = _prepare(monkeypatch, tmp_path)

    async def run():
        books.apply(_book("UP", 0.59, 0.60))
        await _turn(strat, now)
        _flat_then_jump(strat, now, 60000.0 * 1.00005)
        for k in range(1, 11):                                  # hold the new price, then a second jump after the dead time
            strat.record_crypto_price(_update(now + k * 0.25, 60000.0 * 1.00005))
        strat.record_crypto_price(_update(now + 3.0, 60000.0 * 1.00012))
        await asyncio.sleep(0.1)
        await asyncio.gather(*[t for t in strat._tasks])

    asyncio.run(run())
    rec = _records(log)
    assert [(r["side"], r["status"]) for r in rec] == [("U", "sent")]
    assert len(taken) == 1


def _run_jump(monkeypatch, tmp_path, live, answers=None, order_leg_s=None, name="btc_lab_staleask_5m", posts=False):
    """A lab strategy whose sends get `answers` (execution results, in order), else a fill. With `posts`, each
    send marks the post time as the executor does when the order goes out."""
    tmp_path.mkdir(exist_ok=True)
    strat, books, taken, log, start, end, now = _prepare(monkeypatch, tmp_path, live=live, name=name)
    strat.readded = []
    strat.monitor_service._add_or_update_active_order = lambda row: strat.readded.append(row["id"])
    if order_leg_s is not None:
        monkeypatch.setattr(stale_ask, "ORDER_LEG_S", order_leg_s)
    sent = strat.monitor_service._handle_triggered_order
    answers = list(answers or [])

    async def handle(order, price, price_data):
        await sent(order, price, price_data)
        if posts:
            timing = price_data.setdefault("_timing", {})
            timing["execution_before_create_market_order_at"] = time.perf_counter() - 0.05    # signing: 50 ms
            timing["execution_before_post_order_at"] = time.perf_counter()
            strat.posted_at_ms = time.time() * 1000.0
        return answers.pop(0) if answers else {"success": True, "shares": 8.47, "spent": 5.0}

    strat.monitor_service._handle_triggered_order = handle
    return strat, books, taken, log, now


def test_live_sends_the_paper_decision_at_once(monkeypatch, tmp_path):
    """Same event, side, fair value and limit as paper. Live sends at the decision; paper fills on the book
    ORDER_LEG_S + EXCHANGE_DELAY_S later (0.5 s here, so paper has not sent yet when live has)."""
    out = {}
    for live in (False, True):
        strat, books, taken, log, now = _run_jump(monkeypatch, tmp_path / str(live), live, order_leg_s=0.5)

        async def run():
            books.apply(_book("UP", 0.59, 0.60))
            await _turn(strat, now)
            await _feed(strat, now, 60000.0 * 1.00005)

        asyncio.run(run())
        out[live] = (_records(log), taken, strat._windows[("s1", "c")].rows["U"])
    (paper_rec, paper_taken, _), (live_rec, live_taken, live_row) = out[False], out[True]
    assert paper_rec == [] and paper_taken == []                         # paper still waits for its fill time
    rec = live_rec[0]
    assert rec["mode"] == "live" and rec["strat_id"] == "s1" and rec["status"] == "sent" and rec["side"] == "U"
    assert rec["send_ms"] == rec["decision_ms"] == rec["planned_fill_ms"]
    assert rec["outcome"] == "filled" and rec["fill_shares"] == 8.47 and rec["fill_spent"] == 5.0
    assert [(oid, price) for oid, price, _ in live_taken] == [("u1", rec["limit"])]
    assert live_taken[0][2]["best_ask"] == 0.60
    assert rec["sim_shares"] == 0 and rec["fill_ms"] is None             # no paper walk on a live send
    assert rec["book_at_shadow"] == [[0.6, 100.0]] and rec["shadow_sim_shares"] > 8   # the book paper would use
    assert live_row["updown_parameters"] == {"slippage_cents": 0, "fak_attempts": 1, "daily_stake_cap": True,
                                             "own_depth": True}

    # The paper decision of the same event, with the normal short delay: the same order.
    strat, books, taken, log, now = _run_jump(monkeypatch, tmp_path / "paper", False)

    async def run_paper():
        books.apply(_book("UP", 0.59, 0.60))
        await _turn(strat, now)
        await _feed(strat, now, 60000.0 * 1.00005)

    asyncio.run(run_paper())
    paper = _records(log)[0]
    assert paper["mode"] == "paper" and paper["outcome"] == "filled" and paper["sim_shares"] > 8
    for key in ("side", "fair", "fair_before", "limit", "ask_at_decision", "row_id", "binance_event_ms"):
        assert paper[key] == rec[key], key
    assert [(oid, price) for oid, price, _ in taken] == [("u1", rec["limit"])]
    assert strat._windows[("s1", "c")].rows["U"]["updown_parameters"] == live_row["updown_parameters"]


def test_live_no_match_frees_the_side_for_a_later_event(monkeypatch, tmp_path):
    no_match = {"success": False, "no_match": True, "error": "no orders found to match with FAK order"}
    strat, books, taken, log, now = _run_jump(monkeypatch, tmp_path, True, answers=[no_match])

    async def run():
        books.apply(_book("UP", 0.59, 0.60))
        await _turn(strat, now)
        await _feed(strat, now, 60000.0 * 1.00005)               # the first FAK finds nothing
        for k in range(1, 11):                                  # hold the new price, then a second jump after the dead time
            strat.record_crypto_price(_update(now + k * 0.25, 60000.0 * 1.00005))
        strat.record_crypto_price(_update(now + 3.0, 60000.0 * 1.00012))
        await asyncio.sleep(0.1)
        await asyncio.gather(*[t for t in strat._tasks])

    asyncio.run(run())
    rec = _records(log)
    assert [(r["side"], r["status"], r["outcome"]) for r in rec] == [("U", "sent", "no_match"), ("U", "sent", "filled")]
    assert [oid for oid, _, _ in taken] == ["u1", "u1"] and rec[1]["limit"] > rec[0]["limit"]
    assert strat.readded == ["u1"]               # back in the monitor index, so its book stays subscribed


def test_an_unresolved_live_order_keeps_the_side_taken(monkeypatch, tmp_path):
    unresolved = {"success": False, "unresolved": True, "order_id_clob": "0xo", "error": "not resolved"}
    strat, books, taken, log, now = _run_jump(monkeypatch, tmp_path, True, answers=[unresolved])

    async def run():
        books.apply(_book("UP", 0.59, 0.60))
        await _turn(strat, now)
        await _feed(strat, now, 60000.0 * 1.00005)
        for k in range(1, 11):
            strat.record_crypto_price(_update(now + k * 0.25, 60000.0 * 1.00005))
        strat.record_crypto_price(_update(now + 3.0, 60000.0 * 1.00012))
        await asyncio.sleep(0.1)
        await asyncio.gather(*[t for t in strat._tasks])

    asyncio.run(run())
    assert [r["outcome"] for r in _records(log)] == ["unresolved"] and len(taken) == 1 and strat.readded == []


def test_each_margin_rule_buys_up_to_its_own_limit(monkeypatch, tmp_path):
    out = {}
    for name in ("btc_lab_staleask_5m", "btc_lab_staleaskm1_5m", "btc_lab_staleaskp2_5m"):
        strat, books, taken, log, now = _run_jump(monkeypatch, tmp_path / name, False, name=name)

        async def run():
            books.apply(_book("UP", 0.59, 0.60))
            await _turn(strat, now)
            await _feed(strat, now, 60000.0 * 1.00005)

        asyncio.run(run())
        rec = _records(log)[0]
        out[name] = (rec["margin"], rec["limit"], rec["fair"], taken[0][1])
    (m3, l3, fair, sent3), (m1, l1, _, sent1), (p2, lp2, _, sentp2) = out.values()
    assert (m3, m1, p2) == (0.03, 0.01, -0.02)
    assert l3 == stale_ask.limit_price(fair, 0.03) and sent3 == l3
    assert round(l1 - l3, 2) == 0.02 and sent1 == l1 and round(lp2 - l3, 2) == 0.05 and sentp2 == lp2


def test_live_stake_cap_keeps_the_side_taken(monkeypatch, tmp_path):
    capped = {"success": False, "error": "daily live stake cap reached", "stake_cap": True}
    strat, books, taken, log, now = _run_jump(monkeypatch, tmp_path, True, answers=[capped])

    async def run():
        books.apply(_book("UP", 0.59, 0.60))
        await _turn(strat, now)
        await _feed(strat, now, 60000.0 * 1.00005)

    asyncio.run(run())
    rec = _records(log)
    assert [r["outcome"] for r in rec] == ["stake_cap"]
    assert "U" in strat._windows[("s1", "c")].state["stale_sides"]


def test_a_live_order_refused_before_the_post_is_logged_as_not_sent(monkeypatch, tmp_path):
    """A deactivated bot (or no client) sends nothing: the line says not_sent, and the report leaves it out of
    the sent orders. A failure after the post stays 'failed' and has the post time."""
    refused = {"success": False, "error": "strategy s1 is deactivated: live order not sent"}
    out = {}
    for posts in (False, True):
        strat, books, taken, log, now = _run_jump(monkeypatch, tmp_path / str(posts), True, answers=[refused],
                                                  posts=posts)

        async def run():
            books.apply(_book("UP", 0.59, 0.60))
            await _turn(strat, now)
            await _feed(strat, now, 60000.0 * 1.00005)

        asyncio.run(run())
        out[posts] = (_records(log)[0], getattr(strat, "posted_at_ms", None))
    assert out[False][0]["outcome"] == "not_sent" and out[False][0]["post_ms"] is None
    (rec, posted_at_ms) = out[True]
    assert rec["outcome"] == "failed" and abs(rec["post_ms"] - posted_at_ms) < 20     # the POST, after signing


def test_a_live_row_that_could_not_be_claimed_is_not_sent_and_keeps_its_side(monkeypatch, tmp_path):
    """The row was no longer open in the DB (another send has it, or the bot left live trading): nothing went
    out, and the side stays taken, so the bot does not send for it again."""
    not_claimed = {"success": False, "not_sent": True, "error": "Live order is no longer eligible for execution"}
    strat, books, taken, log, now = _run_jump(monkeypatch, tmp_path, True, answers=[not_claimed])

    async def run():
        books.apply(_book("UP", 0.59, 0.60))
        await _turn(strat, now)
        await _feed(strat, now, 60000.0 * 1.00005)

    asyncio.run(run())
    assert [r["outcome"] for r in _records(log)] == ["not_sent"]
    assert "U" in strat._windows[("s1", "c")].state["stale_sides"] and strat.readded == []


def test_bad_updates_do_not_break_the_feed(monkeypatch, tmp_path):
    strat, books, taken, log, start, end, now = _prepare(monkeypatch, tmp_path)

    async def run():
        await _turn(strat, now)
        strat.record_crypto_price({"symbol": "btcusdt", "stream": "spot", "value": 60000.0})
        strat.record_crypto_price({"symbol": "btcusdt", "stream": "spot", "value": "x", "received_timestamp": "y"})

    asyncio.run(run())
    assert _records(log) == [] and taken == []


def test_a_bot_with_its_margin_in_its_settings_gets_the_limit_of_its_old_name(monkeypatch, tmp_path):
    """The 5 stale-ask bots move to one template with margin_cents: each keeps the limit of its old name."""
    def limit(name, params):
        strat, books, taken, log, now = _run_jump(monkeypatch, tmp_path / f"{name}{params}", False, name=name)
        for side in strat.monitor_service.active_orders["c"].values():
            side[0]["updown_parameters"] = params

        async def run():
            books.apply(_book("UP", 0.59, 0.60))
            await _turn(strat, now)
            await _feed(strat, now, 60000.0 * 1.00005)

        asyncio.run(run())
        rec = _records(log)[0]
        return rec["margin"], rec["limit"], taken[0][1]

    for old, cents in (("staleask", 3), ("staleaskm2", 2), ("staleaskm1", 1), ("staleaskm0", 0), ("staleaskp2", -2)):
        before = limit(f"btc_lab_{old}_5m", None)
        assert limit("btc_lab_staleask_5m", {"margin_cents": cents}) == before, old
        assert before[0] == round(cents / 100, 2)
    assert stale_ask.margin_for("staleask", None) == 0.03
    assert stale_ask.margin_for("staleaskm2", {"margin_cents": 1}) == 0.01            # the setting wins
    assert stale_ask.margin_for("staleask", {"margin_cents": "x"}) == 0.03             # a bad value: the name


def test_the_sizing_rule_sets_the_stake_of_the_buy(monkeypatch, tmp_path):
    """Fixed dollars spends the budget; Kelly f x budget (half: f/2), at most the budget; fixed shares the count
    at the ask. The walk, the order and the log use that stake; the row's budget is kept for a later event."""
    def run_with(params, live=False, budget=5.0):
        strat, books, taken, log, now = _run_jump(monkeypatch, tmp_path / f"{params}{live}", live)
        for side in strat.monitor_service.active_orders["c"].values():
            side[0]["updown_parameters"] = params
            side[0]["order_size_usdc"] = budget

        async def run():
            books.apply(_book("UP", 0.59, 0.60))
            await _turn(strat, now)
            await _feed(strat, now, 60000.0 * 1.00005)

        asyncio.run(run())
        return _records(log)[0], taken, strat._windows[("s1", "c")]

    rec, taken, _ = run_with(None)
    assert rec["sizing"] == "usd" and rec["stake_usdc"] == 5.0 and rec["kelly_f"] is None
    assert taken[0][2].get("best_ask") == 0.60
    for sizing, fraction in ((2, 1.0), (3, 0.5)):
        rec, taken, window = run_with({"margin_cents": 3, "sizing": sizing, "budget_usdc": 20}, budget=20.0)
        f = stale_ask.kelly_fraction(rec["fair"], 0.60)                    # the logged fair is rounded
        assert abs(rec["kelly_f"] - f) < 1e-3 and rec["status"] == "sent"
        assert abs(rec["stake_usdc"] - fraction * f * 20.0) < 1e-2
        assert abs(rec["sim_shares"] * 0.60 - rec["stake_usdc"]) < 1e-3
        assert window.rows["U"]["order_size_usdc"] == rec["stake_usdc"] and window.state["stale_budget"]["U"] == 20.0
        assert window.rows["U"]["updown_parameters"]["stake_usdc"] == rec["stake_usdc"]
    rec, taken, _ = run_with({"sizing": 1, "shares": 6})
    assert rec["sizing"] == "shares" and rec["stake_usdc"] == round(6 * rec["limit"], 4)
    assert rec["sim_shares"] >= 6                                  # the stake is sized at the limit
    rec, taken, window = run_with({"sizing": 2}, live=True, budget=20.0)
    assert rec["mode"] == "live" and window.rows["U"]["order_size_usdc"] == rec["stake_usdc"] < 20.0


def test_a_kelly_stake_under_the_minimum_is_not_sent(monkeypatch, tmp_path):
    strat, books, taken, log, now = _run_jump(monkeypatch, tmp_path, False)
    for side in strat.monitor_service.active_orders["c"].values():
        side[0]["updown_parameters"] = {"sizing": 3}
        side[0]["order_size_usdc"] = 1.0

    async def run():
        books.apply(_book("UP", 0.59, 0.60))
        await _turn(strat, now)
        await _feed(strat, now, 60000.0 * 1.00005)

    asyncio.run(run())
    rec = _records(log)
    assert [r["status"] for r in rec] == ["small_stake"] and rec[0]["stake_usdc"] < stale_ask.MIN_STAKE_USDC
    assert taken == [] and not strat._windows[("s1", "c")].state["stale_sides"]
    assert rec[0]["shadow_sim_shares"] > 1.6                      # the shadow walks the budget, not the stake


def test_paper_waits_a_drawn_exchange_hold_before_its_fill(monkeypatch, tmp_path):
    """The paper fill lands ORDER_LEG_S plus one of the measured live holds after the decision, and the record
    says which hold the decision drew."""
    strat, books, taken, log, start, end, now = _prepare(monkeypatch, tmp_path)
    monkeypatch.setattr(stale_ask, "HOLD_SAMPLES_MS", (40,))

    async def run():
        books.apply(_book("UP", 0.59, 0.60))
        await _turn(strat, now)
        _flat_then_jump(strat, now, 60000.0 * 1.00005)
        await asyncio.sleep(0.02)
        assert not log.exists() or all(r["fill_ms"] is None for r in _records(log))   # still held
        await asyncio.sleep(0.08)
        await asyncio.gather(*[t for t in strat._tasks])

    asyncio.run(run())
    rec = _records(log)
    assert len(rec) == 1 and rec[0]["status"] == "sent" and rec[0]["hold_ms"] == 40
    assert rec[0]["planned_fill_ms"] - rec[0]["decision_ms"] == pytest.approx(50.0, abs=0.01)
    assert rec[0]["fill_ms"] is not None and [oid for oid, _, _ in taken] == ["u1"]


def test_a_hold_that_outlives_the_market_buys_nothing(monkeypatch, tmp_path):
    """A decision in the last second with a long drawn hold: the market ends before the paper fill, so the
    exchange would have killed the order. Nothing is bought and the line says `expired`."""
    strat, books, taken, log, start, end, now = _prepare(monkeypatch, tmp_path)
    monkeypatch.setattr(stale_ask, "HOLD_SAMPLES_MS", (40,))
    late = end - 1.01                                      # still before the rule's stop (end - 1)
    strat._now = lambda: late
    _chainlink(strat.signals, "btc", range(start - 400, end - 36), lambda s: 60000 + (s % 2), twap=lambda s: 60000.5)

    async def run():
        books.apply(_book("UP", 0.59, 0.60))
        await _turn(strat, late)
        _flat_then_jump(strat, late, 60000.0 * 1.00005)
        strat._now = lambda: end + 0.05                    # the hold lands after the market end
        await asyncio.sleep(0.1)
        await asyncio.gather(*[t for t in strat._tasks])

    asyncio.run(run())
    rec = _records(log)
    assert len(rec) == 1 and rec[0]["status"] == "expired" and rec[0]["hold_ms"] == 40
    assert taken == [] and rec[0]["fill_ms"] is None
    assert "U" not in strat._stale_windows("btc")[0].state["stale_sides"]      # the side is free again


def _prepare_4h(monkeypatch, tmp_path):
    """A BTC 4h window 30 s before its end. The Chainlink buffer (30 minutes) no longer holds the start report."""
    log = tmp_path / "stale.jsonl"
    monkeypatch.setenv(stale_ask.LOG_PATH_ENV, str(log))
    monkeypatch.setattr(stale_ask, "ORDER_LEG_S", 0.01)
    monkeypatch.setattr(stale_ask, "EXCHANGE_DELAY_S", 0.0)
    strat, books, _, _, taken, start, end = _setup("btc_lab_staleask_4h", minutes=240)
    now = end - 30
    strat._now = lambda: now
    for side in ("UP", "DN"):
        strat.monitor_service.active_orders["c"][side][0]["market_slug"] = f"btc-updown-4h-{start}"
    _chainlink(strat.signals, "btc", range(end - 600, end - 36), lambda s: 60000 + (s % 2), twap=lambda s: 60000.5)
    return strat, books, taken, log, start, end, now


def test_a_4h_window_keeps_its_start_report_beyond_the_chainlink_buffer():
    start, end = 1_700_000_100, 1_700_000_100 + 4 * 3600
    now = end - 30
    seen, missed = Signals(), Signals()                   # missed: started after the open
    twap = lambda s: 59990.0 if s == start else 60000.5
    _chainlink(seen, "btc", range(start, end - 36), lambda s: 60000 + (s % 2), twap=twap)
    _chainlink(missed, "btc", range(end - 600, end - 36), lambda s: 60000 + (s % 2), twap=twap)
    assert seen.strike("btc", start) is None              # trimmed from the 30-minute buffer...
    assert seen.has_strike("btc", start, end)             # ...but kept
    fair = seen.fair_up("btc", start, end, now)
    assert fair > 0.99                                    # 10 USD over the strike, 30 s left
    assert not missed.has_strike("btc", start, end) and missed.fair_up("btc", start, end, now) is None
    missed.set_strike("btc", start, 59990.0)              # the market's start price
    assert missed.fair_up("btc", start, end, now) == fair
    seen.set_strike("btc", start, 61000.0)                # the official report wins
    assert seen.fair_up("btc", start, end, now) == fair


def test_the_market_start_price_serves_only_long_windows_and_only_after_a_volatility_warm_up():
    """A 5m window sharing its start with a 4h window keeps the old rule after a restart; a 4h window waits for
    SIGMA_WINDOW_S of reports, since the volatility of a few seconds after a restart is far off."""
    end = 1_700_000_100 + 4 * 3600
    now, s5 = end - 30, end - 300
    sig = Signals()                                       # no reports at s5 - 60 .. s5: no strike for s5
    _chainlink(sig, "btc", [t for t in range(end - 600, end - 36) if not s5 - 60 <= t <= s5],
               lambda s: 60000 + (s % 2))
    sig.set_strike("btc", s5, 59990.0)
    assert sig.fair_up("btc", s5, s5 + 300, now) is None
    assert sig.fair_up("btc", s5, s5 + 4 * 3600, now) > 0.5         # 10 USD over the strike, almost 4 h left
    short = Signals()                                     # 100 s of reports since the restart
    _chainlink(short, "btc", range(end - 136, end - 36), lambda s: 60000 + (s % 2))
    short.set_strike("btc", s5, 59990.0)
    assert short.fair_up("btc", s5, s5 + 4 * 3600, now) is None


def test_a_4h_window_with_no_start_report_reads_the_market_start_price_and_buys_with_no_hold(monkeypatch, tmp_path):
    """After a restart during a 4h window the start report is gone: the strategy reads `priceToBeat` once, then
    trades. The 4h market has no taker delay, so paper fills ORDER_LEG_S after the decision."""
    strat, books, taken, log, start, end, now = _prepare_4h(monkeypatch, tmp_path)
    monkeypatch.setattr(stale_ask, "HOLD_SAMPLES_MS", (40,))
    calls = []
    strat.polymarket_api = SimpleNamespace(
        get_event_by_slug=lambda slug, timeout: calls.append(slug) or {"eventMetadata": {"priceToBeat": 60000.5}})

    async def run():
        books.apply(_book("UP", 0.59, 0.60))
        await _turn(strat, now)
        strat.record_crypto_price(_update(now - 61, 60000.0))        # no strike: the read starts
        strat.record_crypto_price(_update(now - 60.5, 60000.0))      # one read at a time
        await asyncio.sleep(0.05)
        await asyncio.gather(*[t for t in strat._tasks])
        assert calls == [f"btc-updown-4h-{start}"] and strat.signals.has_strike("btc", start, end)
        await _feed(strat, now, 60000.0 * 1.00005)

    asyncio.run(run())
    rec = _records(log)
    assert len(rec) == 1 and rec[0]["status"] == "sent" and rec[0]["side"] == "U" and rec[0]["hold_ms"] == 0
    assert rec[0]["planned_fill_ms"] - rec[0]["decision_ms"] == pytest.approx(10.0, abs=0.01)
    assert [oid for oid, _, _ in taken] == ["u1"] and len(calls) == 1


def test_a_5m_window_with_no_start_report_reads_nothing_and_buys_nothing(monkeypatch, tmp_path):
    """The start price read is for windows longer than the Chainlink buffer: a 5m window that began before a
    restart keeps the old rule (no strike, no trade)."""
    log = tmp_path / "stale.jsonl"
    monkeypatch.setenv(stale_ask.LOG_PATH_ENV, str(log))
    strat, books, _, _, taken, start, end = _setup("btc_lab_staleask_5m")
    now = end - 30
    strat._now = lambda: now
    _chainlink(strat.signals, "btc", range(start + 30, end - 36), lambda s: 60000 + (s % 2), twap=lambda s: 60000.5)
    calls = []
    strat.polymarket_api = SimpleNamespace(get_event_by_slug=lambda slug, timeout: calls.append(slug) or {})

    async def run():
        books.apply(_book("UP", 0.59, 0.60))
        await _turn(strat, now)
        await _feed(strat, now, 60000.0 * 1.00005)

    asyncio.run(run())
    assert calls == [] and _records(log) == [] and taken == []


def test_a_4h_bot_with_two_buys_per_side_buys_again_on_its_next_row_after_the_gap(monkeypatch, tmp_path):
    """buys 2, buy_gap_s 60: a move 30 s after the first buy is inside the gap and buys nothing; a move 100 s
    after it buys on the side's second row; after the second buy the side has no buys left."""
    strat, books, taken, log, start, end, _ = _prepare_4h(monkeypatch, tmp_path)
    strat.signals.set_strike("btc", start, 60000.5)
    params = {"buys": 2, "buy_gap_s": 60}
    ups = strat.monitor_service.active_orders["c"]["UP"]
    ups.append({**ups[0], "id": "u2"})
    for side in ("UP", "DN"):
        for row in strat.monitor_service.active_orders["c"][side]:
            row["updown_parameters"] = dict(params)
    assert strat.rows_per_side("btc_lab_staleask_4h", params) == 2
    assert strat.rows_per_side("btc_lab_staleask_5m", None) == 1 and strat.rows_per_side("btc_lab_spot10_5m", params) == 1
    async def handle_triggered(order, price, price_data):
        taken.append((order["id"], price, price_data))
        order["status"] = "filled"
        return {"success": True, "shares": 8.0, "spent": 4.8}

    strat.monitor_service._handle_triggered_order = handle_triggered

    async def jump(t):
        """The Up fair value jumps about 18c; the Down ask (70c) is never stale."""
        strat._now = lambda: t
        books.apply(_book("UP", 0.30, 0.60))
        await _feed(strat, t, 60000.0 * 1.0001)

    async def run():
        books.apply(_book("UP", 0.30, 0.60))
        await _turn(strat, end - 260)
        await jump(end - 260)                             # buy 1
        await jump(end - 230)                             # 30 s later: inside the gap
        await jump(end - 160)                             # buy 2, on the other Up row
        await jump(end - 90)                              # no Up row left

    asyncio.run(run())
    sent = [r for r in _records(log) if r["status"] == "sent"]
    assert [r["side"] for r in sent] == ["U", "U"] and all(r["outcome"] == "filled" for r in sent)
    assert sorted(r["row_id"] for r in sent) == ["u1", "u2"] and sorted(oid for oid, _, _ in taken) == ["u1", "u2"]
    assert sent[1]["decision_ms"] - sent[0]["decision_ms"] == pytest.approx(100_000, abs=1)


def test_a_4h_bot_with_alternate_buys_the_sides_in_turn_and_has_no_gap(monkeypatch, tmp_path):
    """alternate 1, buys 2: after an Up buy a second Up move buys nothing; a Down move buys Down; then an Up move
    30 s after the first Up buy (inside buy_gap_s) buys on the second Up row."""
    strat, books, taken, log, start, end, _ = _prepare_4h(monkeypatch, tmp_path)
    strat.signals.set_strike("btc", start, 60000.5)
    params = {"buys": 2, "buy_gap_s": 60, "alternate": 1}
    for side, oid in (("UP", "u2"), ("DN", "d2")):
        rows = strat.monitor_service.active_orders["c"][side]
        rows.append({**rows[0], "id": oid})
        for row in rows:
            row["updown_parameters"] = dict(params)

    async def handle_triggered(order, price, price_data):
        taken.append((order["id"], price, price_data))
        order["status"] = "filled"
        return {"success": True, "shares": 8.0, "spent": 4.8}

    strat.monitor_service._handle_triggered_order = handle_triggered

    async def jump(t, up):
        """Up: the Up fair value jumps, the Down ask (70c) is never stale. Down: the mirror (Down ask 40c)."""
        strat._now = lambda: t
        books.apply(_book("UP", 0.30, 0.60) if up else _book("UP", 0.60, 0.90))
        await _feed(strat, t, 60000.0 * (1.0001 if up else 0.9999))

    async def run():
        books.apply(_book("UP", 0.30, 0.60))
        await _turn(strat, end - 260)
        await jump(end - 260, True)                       # buy 1: Up
        await jump(end - 250, True)                       # Up again: not its turn
        await jump(end - 240, False)                      # buy 2: Down
        await jump(end - 230, True)                       # buy 3: Up, 30 s after buy 1

    asyncio.run(run())
    sent = [r for r in _records(log) if r["status"] == "sent"]
    assert [r["side"] for r in sent] == ["U", "D", "U"] and all(r["outcome"] == "filled" for r in sent)
    ids = [oid for oid, _, _ in taken]
    assert [i[0] for i in ids] == ["u", "d", "u"] and sorted(ids) == ["d2", "u1", "u2"]   # one row per buy


def test_with_alternate_the_other_side_waits_while_an_order_is_in_flight(monkeypatch, tmp_path):
    """alternate 1: a Down move while the Up order waits for its fill buys nothing, so the turns follow the
    decisions even when the two fills could end in either order."""
    strat, books, taken, log, start, end, _ = _prepare_4h(monkeypatch, tmp_path)
    strat.signals.set_strike("btc", start, 60000.5)
    for side in ("UP", "DN"):
        for row in strat.monitor_service.active_orders["c"][side]:
            row["updown_parameters"] = {"buys": 2, "alternate": 1}
    window = None

    async def run():
        nonlocal window
        books.apply(_book("UP", 0.30, 0.60))
        await _turn(strat, end - 260)
        window = next(w for w in strat._windows.values() if hasattr(w, "rows"))
        window.state["stale_inflight"] = {"U"}            # an Up order with no answer yet
        strat._now = lambda: end - 250
        books.apply(_book("UP", 0.60, 0.90))
        await _feed(strat, end - 250, 60000.0 * 0.9999)

    asyncio.run(run())
    assert [r for r in _records(log) if r["status"] == "sent"] == [] and taken == []


# --- retry_at_fair: one more order at the fair value when the first buys nothing ---------------------------

NO_MATCH = {"success": False, "no_match": True, "error": "no orders found to match with FAK order"}


async def _drain(strat):
    """Wait for every stale-ask task, also the retries that a finished task starts."""
    await asyncio.sleep(0.1)
    while strat._tasks:
        await asyncio.gather(*list(strat._tasks))
        await asyncio.sleep(0.1)


def _retry_jump(monkeypatch, tmp_path, live, answers, retry=1, on_send=None):
    strat, books, taken, log, now = _run_jump(monkeypatch, tmp_path, live, answers=answers)
    if on_send is not None:
        handle = strat.monitor_service._handle_triggered_order

        async def send(order, price, price_data):
            on_send(books, len(taken))
            return await handle(order, price, price_data)

        strat.monitor_service._handle_triggered_order = send

    async def run():
        books.apply(_book("UP", 0.59, 0.60))
        await _turn(strat, now)
        _set_params(strat, retry_at_fair=retry)
        _flat_then_jump(strat, now, 60000.0 * 1.00005)
        await _drain(strat)

    asyncio.run(run())
    # A retry not sent writes its line at once, before the first order's line (which waits for its shadow book).
    return strat, taken, sorted(_records(log), key=lambda r: r["attempt"])


def test_live_retry_at_fair_sends_a_second_fak_capped_at_the_fair_value(monkeypatch, tmp_path):
    strat, taken, rec = _retry_jump(monkeypatch, tmp_path, True, [NO_MATCH])
    assert [(r["attempt"], r["status"], r["outcome"]) for r in rec] == [(1, "sent", "no_match"), (2, "sent", "filled")]
    first, retry = rec
    assert retry["limit"] == stale_ask.limit_price(first["fair"], 0.0) and retry["margin"] == 0.0
    assert retry["fair"] == first["fair"] and retry["row_id"] == first["row_id"] == "u1"
    assert retry["decision_ms"] >= first["decision_ms"] and retry["mode"] == "live"
    assert [(oid, price) for oid, price, _ in taken] == [("u1", first["limit"]), ("u1", retry["limit"])]
    assert retry["limit"] > first["limit"]
    assert "U" in strat._windows[("s1", "c")].state["stale_sides"]          # filled: the row has its buy


def test_live_retry_that_is_killed_too_frees_the_side_and_is_not_retried_again(monkeypatch, tmp_path):
    strat, taken, rec = _retry_jump(monkeypatch, tmp_path, True, [NO_MATCH, NO_MATCH])
    assert [(r["attempt"], r["outcome"]) for r in rec] == [(1, "no_match"), (2, "no_match")] and len(taken) == 2
    window = strat._windows[("s1", "c")]
    assert "U" not in window.state["stale_sides"] and not window.state["stale_inflight"]


def test_live_retry_is_not_sent_when_the_ask_is_above_the_fair_value(monkeypatch, tmp_path):
    def move_book(books, sent):
        if sent == 0:                     # during the first FAK the cheap asks go: the best ask is now 0.99
            books.apply(_book("UP", 0.59, 0.99))

    strat, taken, rec = _retry_jump(monkeypatch, tmp_path, True, [NO_MATCH], on_send=move_book)
    assert [(r["attempt"], r["status"]) for r in rec] == [(1, "sent"), (2, "no_stale_ask")]
    assert rec[1]["ask_at_decision"] == 0.99 and len(taken) == 1
    assert "U" not in strat._windows[("s1", "c")].state["stale_sides"]       # free for a later event


def test_live_retry_is_not_sent_when_the_book_froze_during_the_first_order(monkeypatch, tmp_path):
    def book_freezes(books, sent):
        if sent == 0:                     # the last book message is older than the guard when the retry reads the book
            books.apply(_book("UP", 0.59, 0.60))
            books.clock = lambda: time.monotonic() + stale_ask.BOOK_MAX_AGE_S + 0.5

    strat, taken, rec = _retry_jump(monkeypatch, tmp_path, True, [NO_MATCH], on_send=book_freezes)
    assert [(r["attempt"], r["status"]) for r in rec] == [(1, "sent"), (2, "stale_book")]
    assert len(taken) == 1 and rec[1]["ask_at_decision"] == 0.60
    window = strat._windows[("s1", "c")]
    assert "U" not in window.state["stale_sides"] and not window.state["stale_inflight"]   # free for a later event


def test_without_retry_at_fair_a_killed_fak_is_one_shot(monkeypatch, tmp_path):
    strat, taken, rec = _retry_jump(monkeypatch, tmp_path, True, [NO_MATCH], retry=0)
    assert [(r["attempt"], r["outcome"]) for r in rec] == [(1, "no_match")] and len(taken) == 1


def test_paper_retry_at_fair_walks_the_book_again_after_a_new_hold(monkeypatch, tmp_path):
    """Paper: the ask moves above the first limit during the hold (the first walk finds nothing), but not above
    the fair value, so the retry fills at its own limit after its own hold."""
    ask = stale_ask.limit_price(_fair_of_jump(monkeypatch, tmp_path / "probe"), 0.0)
    strat, books, taken, log, start, end, now = _prepare(monkeypatch, tmp_path)
    monkeypatch.setattr(stale_ask, "HOLD_SAMPLES_MS", (40,))

    async def run():
        books.apply(_book("UP", 0.59, 0.60))
        await _turn(strat, now)
        _set_params(strat, retry_at_fair=1)
        _flat_then_jump(strat, now, 60000.0 * 1.00005)
        await asyncio.sleep(0.02)                                   # the first order is still held
        assert "U" in strat._windows[("s1", "c")].state["stale_sides"]
        books.apply(_book("UP", 0.59, ask))
        await _drain(strat)

    asyncio.run(run())
    rec = sorted(_records(log), key=lambda r: r["attempt"])
    assert [(r["attempt"], r["status"]) for r in rec] == [(1, "no_stale_ask"), (2, "sent")]
    assert rec[1]["hold_ms"] == 40 and rec[1]["limit"] == stale_ask.limit_price(rec[0]["fair"], 0.0) == ask
    assert rec[1]["limit"] > rec[0]["limit"]
    assert rec[1]["sim_shares"] > 0 and [(oid, price) for oid, price, _ in taken] == [("u1", ask)]


def _fair_of_jump(monkeypatch, tmp_path):
    tmp_path.mkdir(exist_ok=True)
    strat, books, taken, log, start, end, now = _prepare(monkeypatch, tmp_path)

    async def run():
        books.apply(_book("UP", 0.59, 0.60))
        await _turn(strat, now)
        await _feed(strat, now, 60000.0 * 1.00005)

    asyncio.run(run())
    return _records(log)[0]["fair"]


def test_a_kelly_retry_is_sized_again_at_the_new_ask_and_not_sent_with_no_edge(monkeypatch, tmp_path):
    """Kelly on the fair value: at the first ask the stake is positive; at an ask equal to the fair value Kelly f
    is under 0, so the retry is logged as small_stake and nothing more is sent."""
    ask = stale_ask.limit_price(_fair_of_jump(monkeypatch, tmp_path / "probe"), 0.0)

    def move_book(books, sent):
        if sent == 0:
            books.apply(_book("UP", 0.59, ask))

    strat, books, taken, log, now = _run_jump(monkeypatch, tmp_path, True, answers=[NO_MATCH])
    handle = strat.monitor_service._handle_triggered_order

    async def send(order, price, price_data):
        move_book(books, len(taken))
        return await handle(order, price, price_data)

    strat.monitor_service._handle_triggered_order = send

    async def run():
        books.apply(_book("UP", 0.59, 0.60))
        await _turn(strat, now)
        _set_params(strat, retry_at_fair=1, sizing=2)
        for side in strat.monitor_service.active_orders["c"].values():
            side[0]["order_size_usdc"] = 100.0
        _flat_then_jump(strat, now, 60000.0 * 1.00005)
        await _drain(strat)

    asyncio.run(run())
    rec = sorted(_records(log), key=lambda r: r["attempt"])
    assert [(r["attempt"], r["status"]) for r in rec] == [(1, "sent"), (2, "small_stake")]
    assert rec[0]["stake_usdc"] > 0 and rec[1]["stake_usdc"] == 0 and len(taken) == 1
    assert rec[1]["l_ms"] == rec[0]["l_ms"]                       # the decision's reaction delay
    assert "U" not in strat._windows[("s1", "c")].state["stale_sides"]


def test_a_live_venue_pause_stops_the_paper_fills_for_a_while(monkeypatch, tmp_path):
    """A live order refused by a venue pause: a paper fill in the next VENUE_PAUSE_S buys nothing (venue_pause)."""
    paused = {"success": False, "rejected": True, "error": "venue pause (trading_disabled), retry after 1s"}
    strat, books, taken, log, now = _run_jump(monkeypatch, tmp_path / "live", True, answers=[paused], posts=True)

    async def run_live():
        books.apply(_book("UP", 0.59, 0.60))
        await _turn(strat, now)
        await _feed(strat, now, 60000.0 * 1.00005)

    asyncio.run(run_live())
    assert [r["outcome"] for r in _records(log)] == ["failed"]
    assert strat._venue_pause_until == pytest.approx(now + strat.VENUE_PAUSE_S)

    (tmp_path / "paper").mkdir()
    paper, books2, taken2, log2, start, end, now2 = _prepare(monkeypatch, tmp_path / "paper")
    paper._venue_pause_until = now2 + 30

    async def run_paper():
        books2.apply(_book("UP", 0.59, 0.60))
        await _turn(paper, now2)
        await _feed(paper, now2, 60000.0 * 1.00005)

    asyncio.run(run_paper())
    rec = _records(log2)
    assert [r["status"] for r in rec] == ["venue_pause"] and taken2 == []


def _coinbase(update):
    return {**update, "stream": "coinbase_spot", "source": "coinbase", "raw": {"type": "match"}}


def test_feed_coinbase_buys_on_a_coinbase_jump_and_ignores_the_binance_one(monkeypatch, tmp_path):
    strat, books, taken, log, start, end, now = _prepare(monkeypatch, tmp_path)

    async def run():
        books.apply(_book("UP", 0.59, 0.60))
        _set_params(strat, feed=1)
        await _turn(strat, now)
        await _feed(strat, now, 60000.0 * 1.00005)        # a Binance jump: not this bot's feed
        assert _records(log) == []
        for k in range(224):                              # the same jump on Coinbase
            strat.signals.record("btc", _coinbase(_update(now - 60 + k * 0.25, 60000.0)))
        for k in range(16):
            strat.record_crypto_price(_coinbase(_update(now - 4 + k * 0.25, 60000.0)))
        strat.record_crypto_price(_coinbase(_update(now, 60000.0 * 1.00005)))
        await asyncio.sleep(0.1)
        await asyncio.gather(*[t for t in strat._tasks])

    asyncio.run(run())
    rec = _records(log)
    assert len(rec) == 1 and rec[0]["side"] == "U" and rec[0]["feed"] == "coinbase"


def test_the_stale_ask_replay_refuses_the_coinbase_feed():
    import pytest
    from backtesting.strategies.staleask.staleask_rules import StaleAsk
    with pytest.raises(ValueError):
        StaleAsk([], feed=1)


# --- event_move_bp: an event from the feed's own move (strategy-lab/mechanism_staleask_oldquote.md) ----------------

def _perp(update):
    return {**update, "stream": "perp_spot", "source": "binance_perp"}


async def _perp_feed(strat, now, final_price, base=60000.0):
    for k in range(224):
        strat.signals.record("btc", _perp(_update(now - 60 + k * 0.25, base)))
    for k in range(16):
        strat.record_crypto_price(_perp(_update(now - 4 + k * 0.25, base)))
    strat.record_crypto_price(_perp(_update(now, final_price)))
    await asyncio.sleep(0.1)
    await asyncio.gather(*[t for t in strat._tasks])


def test_event_move_bp_fires_on_the_perp_move_size_not_on_the_fair_value_move(monkeypatch, tmp_path):
    """feed 2, event_move_bp 2.7, margin 0: a 0.5 bp perp move (a 5c fair-value move this late) makes no event; a
    3 bp move does, and the line says the feed. A Binance spot move of 3 bp is not this bot's feed."""
    strat, books, taken, log, start, end, now = _prepare(monkeypatch, tmp_path)

    async def run():
        books.apply(_book("UP", 0.59, 0.60))
        _set_params(strat, feed=2, event_move_bp=2.7, margin_cents=0)
        await _turn(strat, now)
        await _feed(strat, now, 60000.0 * 1.0003)          # Binance spot: not this bot's feed
        assert _records(log) == []
        await _perp_feed(strat, now, 60000.0 * 1.00005)    # 0.5 bp: under the event size
        assert _records(log) == []
        strat._now = lambda: now + 3
        await _perp_feed(strat, now + 3, 60000.0 * 1.0003)

    asyncio.run(run())
    rec = _records(log)
    assert len(rec) == 1 and rec[0]["side"] == "U" and rec[0]["feed"] == "perp" and rec[0]["status"] == "sent"
    assert [oid for oid, _, _ in taken] == ["u1"]


def test_price_move_detector_has_the_dead_time_per_side():
    d = stale_ask.PriceMoveDetector(2.7)
    assert d.update(100.0, 2.6) is None and d.update(100.1, None) is None
    assert d.update(100.2, 2.7) == "U"
    assert d.update(101.0, 5.0) is None                    # within 2 s of the last Up event
    assert d.update(101.0, -3.0) == "D"
    assert d.update(102.3, 3.0) == "U"
    assert stale_ask.event_move_bp_for({"event_move_bp": 2.7}) == 2.7
    assert stale_ask.event_move_bp_for({}) == 0.0 and stale_ask.event_move_bp_for({"event_move_bp": 0}) == 0.0


def test_the_catalog_takes_the_old_quote_variant_settings():
    from backtesting.infra.strategy_catalog import normalize_parameters
    p = normalize_parameters("staleask", {"feed": 2, "event_move_bp": 2.7, "min_ask_age_s": 2, "margin_cents": 0,
                                          "sizing": 1, "shares": 10})
    assert (p["feed"], p["event_move_bp"], p["min_ask_age_s"], p["margin_cents"]) == (2, 2.7, 2, 0)
    assert normalize_parameters("staleask", {})["event_move_bp"] == 0


def test_the_stale_ask_replay_refuses_the_move_event():
    from backtesting.strategies.staleask.staleask_rules import StaleAsk
    with pytest.raises(ValueError):
        StaleAsk([], event_move_bp=2.7)


@pytest.mark.skipif(sys.version_info < (3, 12), reason="eager tasks need Python 3.12")
def test_a_live_send_starts_inside_the_price_update(monkeypatch, tmp_path):
    """The live send runs in the same call as the decision (an eager task), up to its first wait: it does not wait
    for the rest of this update or other loop work. The decision's bookkeeping (benchmarks, shadow book) follows
    it, and the line keeps its fields."""
    strat, books, taken, log, now = _run_jump(monkeypatch, tmp_path, True)
    seen = {}

    async def run():
        books.apply(_book("UP", 0.59, 0.60))
        await _turn(strat, now)
        _flat_then_jump(strat, now, 60000.0 * 1.00005)
        seen["taken"] = list(taken)                     # no await since the price update
        await asyncio.sleep(0.1)
        await asyncio.gather(*[t for t in strat._tasks])

    asyncio.run(run())
    assert [oid for oid, _, _ in seen["taken"]] == ["u1"]
    rec = _records(log)[0]
    assert rec["status"] == "sent" and rec["outcome"] == "filled"
    assert rec["execution"]["decision_at"] and "decision_horizon_target_at" in rec["execution"]
    assert rec["book_at_shadow"] == [[0.6, 100.0]]


def test_a_live_send_carries_the_tick_receive_and_decision_marks(monkeypatch, tmp_path):
    """The order log's tick-to-trade start: the live send's price data carries the perf_counter of the feed frame's
    receive and of the decision, so the decision and send lines show their ages from the tick."""
    out = {}
    for live in (False, True):
        strat, books, taken, log, now = _run_jump(monkeypatch, tmp_path / str(live), live, order_leg_s=0.01)

        async def run():
            books.apply(_book("UP", 0.59, 0.60))
            await _turn(strat, now)
            for k in range(224):
                strat.signals.record("btc", _update(now - 60 + k * 0.25, 60000.0))
            for k in range(16):
                strat.record_crypto_price(_update(now - 4 + k * 0.25, 60000.0))
            tick = {**_update(now, 60000.0 * 1.00005), "received_perf": time.perf_counter() - 0.002}
            strat.record_crypto_price(tick)
            await asyncio.sleep(0.1)
            await asyncio.gather(*[t for t in strat._tasks])
            return tick["received_perf"]

        received = asyncio.run(run())
        out[live] = (received, taken)
    received, live_taken = out[True]
    marks = live_taken[0][2]["_timing"]
    assert marks["feed_received_at"] == received
    assert received < marks["stale_decide_started_at"] < time.perf_counter()
    assert "_timing" not in out[False][1][0][2]               # paper sends carry no tick marks


@pytest.mark.parametrize("stop, buys", [(5.0, 1), (40.0, 2), (None, 2)])
def test_the_market_cap_refuses_a_second_buy_above_the_bot_cap(monkeypatch, tmp_path, stop, buys):
    """Control 2: cap = max(stop_loss / 4, one order). Stop 5: the second Up buy (4.8 + 4.8 > 5) is refused with
    the status market_cap; stop 40 (cap 10) and no stop take both buys."""
    monkeypatch.setenv("MARKET_CAP_MODE", "live")
    strat, books, taken, log, start, end, _ = _prepare_4h(monkeypatch, tmp_path)
    strat.signals.set_strike("btc", start, 60000.5)
    params = {"buys": 2, "buy_gap_s": 60}
    ups = strat.monitor_service.active_orders["c"]["UP"]
    ups.append({**ups[0], "id": "u2"})
    for side in ("UP", "DN"):
        for row in strat.monitor_service.active_orders["c"][side]:
            row["updown_parameters"] = dict(params)
            row["bot_stop_loss"] = stop

    async def handle_triggered(order, price, price_data):
        taken.append((order["id"], price, price_data))
        order["status"] = "filled"
        return {"success": True, "shares": 8.0, "spent": 4.8}

    strat.monitor_service._handle_triggered_order = handle_triggered

    async def jump(t):
        strat._now = lambda: t
        books.apply(_book("UP", 0.30, 0.60))
        await _feed(strat, t, 60000.0 * 1.0001)

    async def run():
        books.apply(_book("UP", 0.30, 0.60))
        await _turn(strat, end - 260)
        await jump(end - 260)
        await jump(end - 160)

    asyncio.run(run())
    recs = _records(log)
    assert len([r for r in recs if r["status"] == "sent"]) == buys and len(taken) == buys
    assert any(r["status"] == "market_cap" for r in recs) == (buys == 1)


# --- event_move_z: the alt own-move taker altz (strategy-lab/mechanism_altz_staleask.md) ------------------------------

async def _noisy_perp(strat, now, final_price, base=60000.0):
    """One perp trade a second for 200 s, alternating +-0.5 bp around `base` (1 s volatility about 1 bp), then one
    trade at `final_price` at `now` through the hook."""
    for k in range(200):
        t = now - 200 + k
        strat.signals.record("btc", _perp(_update(t, base * (1 + (0.5e-4 if k % 2 else -0.5e-4)))))
    strat.record_crypto_price(_perp(_update(now, final_price)))
    await asyncio.sleep(0.1)
    await asyncio.gather(*[t for t in strat._tasks])


def test_event_move_z_fires_on_a_move_of_z_own_sigmas_and_caps_at_the_ask_plus_2c(monkeypatch, tmp_path):
    """feed 2, event_move_z 3: a 2 bp perp move (about 2 sigma) makes no event; a 6 bp move buys the Up side with a
    FAK capped at its best ask 0.60 + 2c. No fair-value limit."""
    strat, books, taken, log, start, end, now = _prepare(monkeypatch, tmp_path)
    now = end - 60
    strat._now = lambda: now

    async def run():
        books.apply(_book("UP", 0.59, 0.60))
        _set_params(strat, feed=2, event_move_z=3, ask_plus_cents=2, buys=20, buy_gap_s=5)
        await _turn(strat, now)
        await _noisy_perp(strat, now, 60000.0 * 1.0002)
        assert _records(log) == []
        strat._now = lambda: now + 3
        await _noisy_perp(strat, now + 3, 60000.0 * 1.0006)

    asyncio.run(run())
    rec = _records(log)
    assert len(rec) == 1 and rec[0]["side"] == "U" and rec[0]["feed"] == "perp" and rec[0]["status"] == "sent"
    assert rec[0]["limit"] == 0.62
    assert [oid for oid, _, _ in taken] == ["u1"]


def test_event_move_z_makes_no_event_in_the_last_30_s(monkeypatch, tmp_path):
    strat, books, taken, log, start, end, now = _prepare(monkeypatch, tmp_path)
    now = end - 20
    strat._now = lambda: now

    async def run():
        books.apply(_book("UP", 0.59, 0.60))
        _set_params(strat, feed=2, event_move_z=3, ask_plus_cents=2)
        await _turn(strat, now)
        await _noisy_perp(strat, now, 60000.0 * 1.0006)

    asyncio.run(run())
    assert _records(log) == [] and taken == []


def test_z_limit_and_setting():
    assert stale_ask.event_move_z_for({"event_move_z": 3}) == 3 and stale_ask.event_move_z_for({}) == 0.0
    assert stale_ask.z_limit(0.60, {"ask_plus_cents": 2}) == 0.62
    assert stale_ask.z_limit(0.94, {"ask_plus_cents": 2}) == 0.95
    assert stale_ask.z_limit(0.97, {"ask_plus_cents": 2}) is None and stale_ask.z_limit(0.04, {}) is None
    assert stale_ask.z_limit(None, {}) is None and stale_ask.z_limit(0.5, {}) == 0.5
