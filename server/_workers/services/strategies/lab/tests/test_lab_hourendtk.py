"""The 1h end-game taker `hourendtk` (strategy-lab/mechanism_hour_endgame_v2.md): the frozen fair value and pick,
the candle open, the last-30 s window, one fill per market, the 1 s gap after a kill, the paper hold and the live
send through the stale-ask path."""
import asyncio
import json
import math
import os
import sys

SERVER_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), *[".."] * 5))
if SERVER_DIR not in sys.path:
    sys.path.insert(0, SERVER_DIR)

from _workers.services.strategies import lab_strategy  # noqa: E402
from _workers.services.strategies.lab import rules, stale_ask  # noqa: E402
from _workers.services.strategies.lab.tests.test_lab import _book, _setup  # noqa: E402

NAME = "btc_lab_hourendtk_1h"
OPEN = 60000.0


def _update(t, price, event_lag_ms=100):
    return {"symbol": "btcusdt", "stream": "spot", "source": "binance", "value": price,
            "timestamp": int(t * 1000) - event_lag_ms, "received_timestamp": int(t * 1000),
            "raw": {"T": int(t * 1000) - event_lag_ms, "s": "BTCUSDT", "p": str(price)}}


def _binance_rest(monkeypatch, first_ms_after_start=200, price=OPEN):
    """The Binance REST read of the candle open: the first trade `first_ms_after_start` after the start (None when
    that is after the 30 s wait). Returns the list of reads."""
    reads = []

    def first_trade(coin, start_s, wait_ms=stale_ask.ENDGAME_OPEN_WAIT_MS, timeout=5.0):
        reads.append((coin, start_s))
        if first_ms_after_start is None or first_ms_after_start >= wait_ms:
            return None
        return price, start_s * 1000 + first_ms_after_start
    monkeypatch.setattr(stale_ask, "binance_first_trade", first_trade)
    return reads


def _prepare(monkeypatch, tmp_path, live=False, result=None, first_ms_after_start=200):
    log = tmp_path / "stale.jsonl"
    monkeypatch.setenv(stale_ask.LOG_PATH_ENV, str(log))
    monkeypatch.setattr(stale_ask, "ORDER_LEG_S", 0.0)
    monkeypatch.setattr(stale_ask, "HOLD_SAMPLES_MS", (0,))
    monkeypatch.setattr(stale_ask, "HOLD_BUCKETS_MS", ())
    _binance_rest(monkeypatch, first_ms_after_start)
    strat, books, _, _, taken, start, end = _setup(NAME, minutes=60, live=live)
    if result is not None:
        async def handle(order, price, price_data):
            taken.append((order["id"], price, price_data))
            return dict(result)
        strat.monitor_service._handle_triggered_order = handle
    clock = {"now": start - 5}
    strat._now = lambda: clock["now"]
    return strat, books, taken, log, start, end, clock


def _records(log):
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


async def _settle(strat):
    await asyncio.sleep(0.05)
    await asyncio.gather(*[t for t in strat._tasks])


async def _tick(strat, clock, t, price, lag_ms=100):
    clock["now"] = t
    strat.record_crypto_price(_update(t, price, lag_ms))
    await _settle(strat)


async def _open_and_history(strat, clock, start, end, last_quiet):
    """The window, a trade 0.2 s after the start (the open), then a flat feed with a small wiggle up to `last_quiet`."""
    clock["now"] = start - 5
    await strat.on_clock(start - 5)
    await _tick(strat, clock, start + 0.3, OPEN, lag_ms=100)            # trade time start + 0.2 s: the open
    await _tick(strat, clock, start + 1.5, OPEN)                        # the REST read of the open (1 s after)
    t = end - 400.0
    k = 0
    while t < last_quiet:
        strat.signals.record("btc", _update(t, OPEN * (1 + 0.00001 * (k % 2))))
        t += 1.0
        k += 1


# --- the frozen formulas ---------------------------------------------------------------------------------------

def test_fair_value_is_the_frozen_candle_formula():
    f = stale_ask.endgame_fair_up(60000.0, 60000.0, 1e-4, 10.0, 0.01)   # at the open, half a tick: just over 0.5
    assert 0.5 < f < 0.5002
    x = (math.log(60030.0 / 60000.0) + 0.005 / 60000.0) / (1e-4 * math.sqrt(10.0))
    assert math.isclose(stale_ask.endgame_fair_up(60000.0, 60030.0, 1e-4, 10.0, 0.01),
                        0.5 * math.erfc(-x / math.sqrt(2)), rel_tol=1e-12)
    # sigma floor 0.3 bp per sqrt(s) and tau floor 0.05 s
    assert stale_ask.endgame_fair_up(60000.0, 60001.0, 0.0, 0.0, 0.01) == stale_ask.endgame_fair_up(
        60000.0, 60001.0, stale_ask.ENDGAME_SIGMA_FLOOR, 0.05, 0.01)


def test_pick_needs_the_margin_after_the_fee_and_the_band():
    fee = stale_ask.fee_per_share
    tok, ask, edge = stale_ask.endgame_pick(0.90, 0.85, 0.20, 0.01)
    assert (tok, ask) == ("U", 0.85) and math.isclose(edge, 0.90 - 0.85 - fee(0.85))
    assert stale_ask.endgame_pick(0.90, 0.885, 0.20, 0.01) is None        # 1.5c gap less a 0.7c fee: under 1c
    assert stale_ask.endgame_pick(0.30, 0.45, 0.60, 0.01) == ("D", 0.60, 0.70 - 0.60 - fee(0.60))
    assert stale_ask.endgame_pick(0.60, 0.45, 0.70, 0.01) is None         # Up ask under the 50c band
    assert stale_ask.endgame_pick(0.999, 0.995, None, 0.0) is None         # over the 99c band
    assert stale_ask.endgame_pick(0.9, None, None, 0.01) is None
    # both sides pass: the larger edge wins
    assert stale_ask.endgame_pick(0.70, 0.55, 0.20, 0.01)[0] == "U"


def test_rule_is_registered_live_and_event_driven():
    assert "hourendtk" in lab_strategy.LIVE_RULES and stale_ask.MARGINS["hourendtk"] == 0.01
    assert stale_ask.ENDGAME_S["hourendtk"] == 30.0
    rule = rules.TAKER_RULES["hourendtk"]
    assert rule.decide(object()) is None and rule.stop(0, 3600) == 3600
    assert rules.rule_name(NAME, "_lab_") == "hourendtk"


# --- inside the lab strategy -----------------------------------------------------------------------------------

def test_paper_buys_the_ask_in_the_last_30_s_with_5_shares(monkeypatch, tmp_path):
    strat, books, taken, log, start, end, clock = _prepare(monkeypatch, tmp_path)

    async def run():
        books.apply(_book("UP", 0.59, 0.60))
        await _open_and_history(strat, clock, start, end, end - 45)
        await _tick(strat, clock, end - 40, OPEN * 1.002)                 # 40 s left: outside the window
        assert taken == [] and _records(log) == []
        await _tick(strat, clock, end - 20, OPEN * 1.002)                 # 20 s left: Up is near certain

    asyncio.run(run())
    rec = _records(log)
    assert len(rec) == 1 and rec[0]["status"] == "sent" and rec[0]["side"] == "U" and rec[0]["mode"] == "paper"
    assert rec[0]["limit"] == 0.60 and rec[0]["margin"] == 0.01 and rec[0]["fair"] > 0.99
    assert rec[0]["sizing"] == "shares" and math.isclose(rec[0]["stake_usdc"], 5 * 0.60)
    assert rec[0]["hold_ms"] == 0 and rec[0]["seconds_left"] == 20.0
    assert [(oid, price) for oid, price, _ in taken] == [("u1", 0.60)]


def test_down_side_and_no_trade_without_the_open(monkeypatch, tmp_path):
    strat, books, taken, log, start, end, clock = _prepare(monkeypatch, tmp_path)

    async def run():
        books.apply(_book("UP", 0.40, 0.41))                              # Down ask 0.60
        await _open_and_history(strat, clock, start, end, end - 45)
        await _tick(strat, clock, end - 20, OPEN * 0.998)

    asyncio.run(run())
    assert [oid for oid, _, _ in taken] == ["d1"] and _records(log)[0]["limit"] == 0.60

    (tmp_path / "noopen").mkdir()
    strat, books, taken, log, start, end, clock = _prepare(monkeypatch, tmp_path / "noopen",
                                                           first_ms_after_start=40000)

    async def no_open():
        books.apply(_book("UP", 0.59, 0.60))
        clock["now"] = start - 5
        await strat.on_clock(start - 5)
        await _tick(strat, clock, start + 40, OPEN)                       # first trade 40 s after the start
        await _tick(strat, clock, end - 20, OPEN * 1.002)

    asyncio.run(no_open())
    assert taken == [] and _records(log) == []


def test_one_fill_per_market(monkeypatch, tmp_path):
    strat, books, taken, log, start, end, clock = _prepare(
        monkeypatch, tmp_path, result={"success": True, "shares": 5.0, "spent": 3.0})

    async def run():
        books.apply(_book("UP", 0.59, 0.60))
        await _open_and_history(strat, clock, start, end, end - 45)
        await _tick(strat, clock, end - 20, OPEN * 1.002)
        await _tick(strat, clock, end - 15, OPEN * 1.002)                 # Up again: the market has its fill
        books.apply(_book("UP", 0.39, 0.40))                              # Down ask 0.61
        await _tick(strat, clock, end - 10, OPEN * 0.998)                 # Down now cheap: still no second buy

    asyncio.run(run())
    assert [oid for oid, _, _ in taken] == ["u1"]
    assert [r["outcome"] for r in _records(log)] == ["filled"]


def test_live_kill_frees_the_market_after_1_s(monkeypatch, tmp_path):
    strat, books, taken, log, start, end, clock = _prepare(monkeypatch, tmp_path, live=True,
                                                           result={"no_match": True})

    async def run():
        books.apply(_book("UP", 0.59, 0.60))
        await _open_and_history(strat, clock, start, end, end - 45)
        await _tick(strat, clock, end - 20, OPEN * 1.002)                 # sent at once, killed
        await _tick(strat, clock, end - 19.5, OPEN * 1.002)               # 0.5 s after: no new decision
        await _tick(strat, clock, end - 18.9, OPEN * 1.002)               # 1.1 s after: a new order

    asyncio.run(run())
    rec = _records(log)
    assert [r["mode"] for r in rec] == ["live", "live"] and [r["outcome"] for r in rec] == ["no_match", "no_match"]
    assert rec[0]["hold_ms"] is None                                      # live: the exchange adds its own hold
    assert [oid for oid, _, _ in taken] == ["u1", "u1"]


def test_paper_hold_is_drawn_on_the_hourly_market(monkeypatch, tmp_path):
    strat, books, taken, log, start, end, clock = _prepare(monkeypatch, tmp_path)
    monkeypatch.setattr(stale_ask, "HOLD_SAMPLES_MS", (40, 40))

    async def run():
        books.apply(_book("UP", 0.59, 0.60))
        await _open_and_history(strat, clock, start, end, end - 45)
        clock["now"] = end - 20
        strat.record_crypto_price(_update(end - 20, OPEN * 1.002))
        assert taken == []                                                 # the paper order waits for its hold
        await asyncio.sleep(0.1)
        await _settle(strat)

    asyncio.run(run())
    rec = _records(log)
    assert rec[0]["hold_ms"] == 40 and round(rec[0]["planned_fill_ms"] - rec[0]["decision_ms"], 6) == 40.0
    assert [oid for oid, _, _ in taken] == ["u1"]


def test_hourly_bots_get_the_new_york_name_slug_of_each_coin():
    from datetime import datetime, timezone
    strat = lab_strategy.LabStrategy(None)
    last = datetime(2026, 11, 13, 15, 0, tzinfo=timezone.utc)            # the previous window ended 10am ET
    for coin, word in (("btc", "bitcoin"), ("eth", "ethereum"), ("sol", "solana"), ("xrp", "xrp")):
        slug, c, minutes, expires, start = strat.define_market_props(last, f"{coin}_lab_hourendtk_1h")
        assert c == coin and minutes == 60 and start >= int(last.timestamp())
        assert slug.startswith(f"{word}-up-or-down-") and slug.endswith("-et")


def test_a_window_made_after_the_start_keeps_the_first_trade_as_the_open(monkeypatch, tmp_path):
    """The rows of a 1h bot start when the market opens, so the window can come a few seconds late. The open is
    still the first trade at or after the start (here 60000), not the first one after the window (60180)."""
    strat, books, taken, log, start, end, clock = _prepare(monkeypatch, tmp_path)

    async def run():
        books.apply(_book("UP", 0.59, 0.60))
        await _tick(strat, clock, start + 0.3, OPEN)                      # no window yet: the open
        await _tick(strat, clock, start + 2.5, OPEN * 1.003)              # no window yet
        clock["now"] = start + 3
        await strat.on_clock(start + 3)                                   # the window comes 3 s late
        await _tick(strat, clock, start + 4, OPEN * 1.003)
        t, k = end - 400.0, 0
        while t < end - 45:
            strat.signals.record("btc", _update(t, OPEN * (1 + 0.00001 * (k % 2))))
            t += 1.0
            k += 1
        await _tick(strat, clock, end - 20, OPEN * 1.002)                 # over 60000, under 60180: Up

    asyncio.run(run())
    rec = _records(log)
    assert len(rec) == 1 and rec[0]["side"] == "U" and rec[0]["fair"] > 0.99
    assert [oid for oid, _, _ in taken] == ["u1"]


def test_no_trade_on_a_window_that_is_not_1h(monkeypatch, tmp_path):
    _binance_rest(monkeypatch)
    from _workers.services.strategies.lab.tests.test_lab import _setup as setup
    log = tmp_path / "stale.jsonl"
    monkeypatch.setenv(stale_ask.LOG_PATH_ENV, str(log))
    monkeypatch.setattr(stale_ask, "ORDER_LEG_S", 0.0)
    monkeypatch.setattr(stale_ask, "HOLD_SAMPLES_MS", (0,))
    monkeypatch.setattr(stale_ask, "HOLD_BUCKETS_MS", ())
    strat, books, _, _, taken, start, end = setup("btc_lab_hourendtk_5m", minutes=5)
    clock = {"now": start - 5}
    strat._now = lambda: clock["now"]

    async def run():
        books.apply(_book("UP", 0.59, 0.60))
        await strat.on_clock(start - 5)
        await _tick(strat, clock, start + 0.3, OPEN)
        await _tick(strat, clock, end - 20, OPEN * 1.002)

    asyncio.run(run())
    assert taken == [] and _records(log) == []


# --- review fixes (PR #203) ------------------------------------------------------------------------------------

def _history(strat, start_t, stop_t, step=1.0):
    t, k = start_t, 0
    while t < stop_t:
        strat.signals.record("btc", _update(t, OPEN * (1 + 0.00001 * (k % 2))))
        t += step
        k += 1


def test_an_order_with_no_clean_answer_blocks_the_other_side(monkeypatch, tmp_path):
    """One fill per market: a live order whose answer is lost (the callback returns None, or raises, after the
    POST) can hide a fill, so the other side stays blocked. Only a kill (no_match) frees the market."""
    for answer in ("none", "raise"):
        (tmp_path / answer).mkdir()
        strat, books, taken, log, start, end, clock = _prepare(monkeypatch, tmp_path / answer, live=True)

        async def handle(order, price, price_data, answer=answer, taken=taken):
            taken.append((order["id"], price, price_data))
            price_data["_timing"] = {"execution_before_post_order_at": 1.0}      # the POST went out
            if answer == "raise":
                raise RuntimeError("booking the fill failed")
            return None
        strat.monitor_service._handle_triggered_order = handle

        async def run():
            books.apply(_book("UP", 0.59, 0.60))
            await _open_and_history(strat, clock, start, end, end - 45)
            await _tick(strat, clock, end - 20, OPEN * 1.002)                 # Up order, answer lost
            books.apply(_book("UP", 0.39, 0.40))                              # Down ask 0.61
            await _tick(strat, clock, end - 8, OPEN * 0.998)                  # Down cheap: no second order

        asyncio.run(run())
        assert [oid for oid, _, _ in taken] == ["u1"], answer


def test_the_open_is_the_binance_first_trade_not_the_first_streamed_update(monkeypatch, tmp_path):
    """The stream drops a trade at the last price and loses the first trades on a reconnect or a restart: the open
    is the Binance REST first trade at or after the start (60000), not the first streamed update (60036)."""
    strat, books, taken, log, start, end, clock = _prepare(monkeypatch, tmp_path)
    reads = _binance_rest(monkeypatch, first_ms_after_start=4)

    async def run():
        books.apply(_book("UP", 0.59, 0.60))
        clock["now"] = start - 5
        await strat.on_clock(start - 5)
        await _tick(strat, clock, start + 12, OPEN * 1.0006)               # reconnect: first update 12 s late
        _history(strat, end - 400, end - 45)
        await _tick(strat, clock, end - 20, OPEN * 1.0003)                 # over 60000, under 60036: Up

    asyncio.run(run())
    assert reads == [("btc", start)]
    rec = _records(log)
    assert len(rec) == 1 and rec[0]["side"] == "U" and rec[0]["fair"] > 0.95
    assert [oid for oid, _, _ in taken] == ["u1"]


def test_the_open_read_is_retried_and_no_trade_waits_for_it(monkeypatch, tmp_path):
    strat, books, taken, log, start, end, clock = _prepare(monkeypatch, tmp_path)
    calls = []

    def flaky(coin, start_s, wait_ms=stale_ask.ENDGAME_OPEN_WAIT_MS, timeout=5.0):
        calls.append(clock["now"])
        if len(calls) == 1:
            raise OSError("network down")
        return OPEN, start_s * 1000 + 200
    monkeypatch.setattr(stale_ask, "binance_first_trade", flaky)

    async def run():
        books.apply(_book("UP", 0.59, 0.60))
        clock["now"] = start - 5
        await strat.on_clock(start - 5)
        _history(strat, end - 400, end - 45)
        await _tick(strat, clock, end - 25, OPEN * 1.002)                  # read fails: no open, no trade
        assert taken == [] and _records(log) == []
        await _tick(strat, clock, end - 23, OPEN * 1.002)                  # 2 s later: no new read yet
        assert len(calls) == 1
        await _tick(strat, clock, end - 19.5, OPEN * 1.002)                # 5.5 s later: read again, still unknown
        await _tick(strat, clock, end - 19, OPEN * 1.002)                  # open known: trade

    asyncio.run(run())
    assert len(calls) == 2 and [oid for oid, _, _ in taken] == ["u1"]


def test_no_decision_on_a_late_frame_or_after_a_binance_outage(monkeypatch, tmp_path):
    strat, books, taken, log, start, end, clock = _prepare(monkeypatch, tmp_path)

    async def run():
        books.apply(_book("UP", 0.59, 0.60))
        await _open_and_history(strat, clock, start, end, end - 45)
        await _tick(strat, clock, end - 20, OPEN * 1.002, lag_ms=2000)     # the frame is 2 s old: no decision
        assert taken == []
        await _tick(strat, clock, end - 19, OPEN * 1.002, lag_ms=900)      # under 1 s: a decision

    asyncio.run(run())
    assert [oid for oid, _, _ in taken] == ["u1"]

    (tmp_path / "gap").mkdir()
    strat, books, taken, log, start, end, clock = _prepare(monkeypatch, tmp_path / "gap")

    async def outage():
        books.apply(_book("UP", 0.59, 0.60))
        await _open_and_history(strat, clock, start, end, end - 200)       # no tick from end - 200 to end - 20
        _history(strat, end - 100, end - 99)                               # one tick: gaps of 100 s and 79 s
        await _tick(strat, clock, end - 20, OPEN * 1.002)

    asyncio.run(outage())
    assert taken == [] and _records(log) == []


def test_no_decision_without_sigma(monkeypatch, tmp_path):
    """Too few ticks for sigma (under 30 seconds in 300 s) but no 60 s gap: no decision, not the sigma floor."""
    strat, books, taken, log, start, end, clock = _prepare(monkeypatch, tmp_path)

    async def run():
        books.apply(_book("UP", 0.59, 0.60))
        clock["now"] = start - 5
        await strat.on_clock(start - 5)
        await _tick(strat, clock, start + 2, OPEN)
        _history(strat, end - 400, end - 21, step=20.0)
        assert strat.signals.sigma_bp("btc", end - 20, 1.0) is None
        await _tick(strat, clock, end - 20, OPEN * 1.0001)                 # floor sigma: F(Up) near 0.77

    asyncio.run(run())
    assert taken == [] and _records(log) == []


def test_binance_first_trade_reads_the_first_agg_trade_of_the_hour(monkeypatch):
    import requests

    seen = {}

    class Response:
        def __init__(self, rows):
            self.rows = rows

        def raise_for_status(self):
            pass

        def json(self):
            return self.rows

    def get(url, params, timeout):
        seen.update(params, url=url)
        return Response([{"p": "60000.01", "T": 1763046000004}] if params["symbol"] == "BTCUSDT" else [])
    monkeypatch.setattr(requests, "get", get)
    assert stale_ask.binance_first_trade("btc", 1763046000) == (60000.01, 1763046000004)
    assert seen["startTime"] == 1763046000000 and seen["endTime"] == 1763046029999 and seen["limit"] == 1
    assert stale_ask.binance_first_trade("eth", 1763046000) is None
