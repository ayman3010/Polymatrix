"""Paper resting bids as calibrated on the live ETH touch probe (2026-11-13, research/twin-calibration): post-only
refusal, cancels ahead at PAPER_CANCEL_SHARE (per order) fed by the books' change callback, a trade counted once in
either event order, and the measured delay tables."""

import asyncio
import time
import statistics
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[4]))

from _workers.services.execution.order_execution_service import OrderExecutionService  # noqa: E402
from _workers.services.execution.paper_resting_orders import PaperRestingOrders  # noqa: E402
from _workers.services.strategies.lab import maker_delays  # noqa: E402
from _workers.services.streams.order_book_state import OrderBookState  # noqa: E402


def _book(asset, bids, asks):
    return {"event_type": "book", "asset_id": asset,
            "bids": [{"price": str(p), "size": str(s)} for p, s in bids],
            "asks": [{"price": str(p), "size": str(s)} for p, s in asks]}


def _change(asset, price, size, side="BUY"):
    return {"event_type": "price_change",
            "price_changes": [{"asset_id": asset, "price": str(price), "size": str(size), "side": side}]}


def _executor(ahead_fraction=1.0):
    """The cancels-ahead tests below join at the back of the level (ahead_fraction 1); the bots use the fill model."""
    books = OrderBookState()
    books.link_pair("UP", "DN")
    ex = OrderExecutionService()
    ex.PAPER_AHEAD_FRACTION = ahead_fraction
    ex.set_order_books(books)
    ex.future_orders_service = SimpleNamespace(stop_loss_view=lambda strat_id: None)

    async def paper(order):
        return True

    ex._order_is_paper = paper
    return ex, books


def _row(token="UP"):
    return {"id": "r1", "token_id": token, "strat_id": "s1", "market_slug": "eth-updown-5m-1", "live_trading": False}


# --- post-only -------------------------------------------------------------------------------------------------

def test_crosses_reads_the_token_ask_and_the_mirrored_pair():
    books = OrderBookState()
    books.link_pair("UP", "DN")
    books.apply(_book("UP", [(0.48, 10)], [(0.50, 10)]))
    paper = PaperRestingOrders(books)
    assert not paper.crosses("UP", 0.49) and paper.crosses("UP", 0.50) and paper.crosses("UP", 0.51)
    # Down: best ask = 1 - Up best bid = 0.52
    assert not paper.crosses("DN", 0.51) and paper.crosses("DN", 0.52)
    assert not paper.crosses("XX", 0.99)            # unknown book: no check


def test_paper_bid_at_the_ask_is_refused_as_live():
    ex, books = _executor()
    books.apply(_book("UP", [(0.48, 10)], [(0.50, 10)]))

    async def run():
        refused = await ex.place_resting_order(_row(), 0.50, 5.0)
        placed = await ex.place_resting_order(_row(), 0.49, 5.0)
        return refused, placed

    refused, placed = asyncio.run(run())
    assert refused is None and placed is not None and placed.startswith("paper-")


# --- cancels ahead ---------------------------------------------------------------------------------------------

K = OrderExecutionService.PAPER_CANCEL_SHARE


def test_set_order_books_feeds_level_drops_to_the_paper_queue():
    ex, books = _executor()
    assert not ex.PAPER_CANCELS_AHEAD and K == 0.9
    books.apply(_book("UP", [(0.48, 100)], [(0.50, 10)]))

    async def run():
        return await ex.place_resting_order(_row(), 0.48, 5.0, paper_cancels_ahead=True)

    key = asyncio.run(run())
    order = ex._paper_resting.orders[key]
    assert order.queue_ahead == 100.0
    books.apply(_change("UP", 0.48, 50))             # 50 shares ahead cancel, no print
    assert abs(order.queue_ahead - (100 - K * 50)) < 1e-9
    # A 60-share print at once: the 50-share drop was this trade's, so 100 - 60 = 40 ahead (not 55 - 60).
    ex.record_market_trade({"asset_id": "UP", "side": "SELL", "price": 0.48, "size": 60})
    assert abs(order.queue_ahead - 40.0) < 1e-9 and ex._paper_resting.matched(key) == 0.0
    ex.record_market_trade({"asset_id": "UP", "side": "SELL", "price": 0.48, "size": 45})
    assert ex._paper_resting.matched(key) == 5.0       # 40 ahead, a 45-share print fills our 5


def test_paper_bids_join_behind_the_fill_model_share_of_the_level():
    from _core.trading import fill_model
    ex, books = _executor(OrderExecutionService.PAPER_AHEAD_FRACTION)
    assert OrderExecutionService.PAPER_AHEAD_FRACTION == fill_model.QUEUE_SHARE["crypto"]
    books.apply(_book("UP", [(0.48, 100)], [(0.50, 10)]))

    async def run():
        return await ex.place_resting_order(_row(), 0.48, 5.0)

    order = ex._paper_resting.orders[asyncio.run(run())]
    assert abs(order.queue_ahead - 100.0 * fill_model.QUEUE_SHARE["crypto"]) < 1e-9


def test_a_paper_bid_that_does_not_ask_keeps_prints_only():
    ex, books = _executor()
    books.apply(_book("UP", [(0.48, 100)], [(0.50, 10)]))

    async def run():
        return await ex.place_resting_order(_row(), 0.48, 5.0)

    order = ex._paper_resting.orders[asyncio.run(run())]
    books.apply(_change("UP", 0.48, 50))
    assert order.queue_ahead == 100.0


def _queue_after(events, cancel_share):
    """Book bid 0.40 x 100, a paper bid of 5 at 0.40; then `events` on the books' clock; the queue after each."""
    t = [0.0]
    books = OrderBookState(clock=lambda: t[0])
    books.link_pair("UP", "DN")
    books.apply(_book("UP", [(0.40, 100)], [(0.42, 10)]))
    paper = PaperRestingOrders(books, cancels_ahead=True, cancel_share=cancel_share)
    books.on_change = paper.refresh_levels
    order = paper.place("k", "UP", 0.40, 5.0)
    out = []
    for at, kind, value in events:
        t[0] = at
        if kind == "level":
            books.apply(_change("UP", 0.40, value))
        else:
            paper.on_trade({"asset_id": "UP", "side": "SELL", "price": 0.40, "size": value})
        out.append(round(order.queue_ahead, 9))
    return out


def test_a_trade_moves_the_queue_once_whether_its_print_or_its_level_drop_comes_first():
    drop_first = [(1.0, "level", 80), (1.017, "print", 20), (2.0, "level", 70)]     # the recorder's usual order
    print_first = [(1.0, "print", 20), (1.017, "level", 80), (2.0, "level", 70)]
    for k in (0.0, 0.7, 1.0):
        a, b = _queue_after(drop_first, k), _queue_after(print_first, k)
        assert a[1] == 80.0 and b[1] == 80.0                      # the 20-share trade: 100 -> 80, once
        assert a[2] == b[2] == 80.0 - k * 10.0                     # the later 10-share cancel counts in full


def test_a_print_long_after_a_cancel_is_a_new_trade():
    # A cancel of 20 (drop, no print), then 5 s later a 20-share print: the print is its own trade, not the cancel.
    out = _queue_after([(1.0, "level", 80), (6.0, "print", 20)], 1.0)
    assert out == [80.0, 60.0]


def test_a_change_on_the_pair_book_reaches_the_down_bid():
    ex, books = _executor()
    books.apply(_book("UP", [(0.48, 10)], [(0.52, 40)]))   # Down bid 0.48 = Up ask 0.52 (Down has no own book)

    async def run():
        return await ex.place_resting_order(_row("DN"), 0.48, 5.0, paper_cancels_ahead=True)

    key = asyncio.run(run())
    order = ex._paper_resting.orders[key]
    assert order.queue_ahead == 40.0
    books.apply(_change("UP", 0.52, 20, side="SELL"))
    assert abs(order.queue_ahead - (40 - K * 20)) < 1e-9


def test_cancel_share_scales_the_pro_rata_cut_and_filters_by_token():
    books = OrderBookState()
    books.link_pair("UP", "DN")
    books.apply(_book("UP", [(0.40, 100)], [(0.45, 10)]))
    paper = PaperRestingOrders(books, cancels_ahead=True, cancel_share=0.5)
    paper.place("k", "UP", 0.40, 10.0)
    books.apply(_change("UP", 0.40, 60))
    paper.refresh_levels(["OTHER"])                  # another market: not checked
    assert paper.orders["k"].queue_ahead == 100.0
    paper.refresh_levels(["DN"])                     # the pair of our token: checked
    assert abs(paper.orders["k"].queue_ahead - 80.0) < 1e-9


def test_book_change_callback_gets_the_applied_tokens_and_never_breaks_the_book():
    books = OrderBookState()
    seen = []
    books.on_change = lambda tokens: seen.append(sorted(tokens))
    books.apply(_book("UP", [(0.40, 100)], [(0.45, 10)]))
    books.apply({"event_type": "price_change", "price_changes": [
        {"asset_id": "UP", "price": "0.40", "size": "90", "side": "BUY"},
        {"asset_id": "DN", "price": "0.60", "size": "90", "side": "SELL"}]})    # DN has no book: not applied
    books.apply_changes([("UP", "0.41", "5", "BUY"), ("DN", "0.59", "5", "SELL")])
    assert seen == [["UP"], ["UP"], ["UP"]]

    def boom(tokens):
        raise RuntimeError("listener error")

    books.on_change = boom
    books.apply_changes([("UP", "0.42", "5", "BUY")])
    assert books.top("UP") == (0.42, 0.45)


# --- delays ----------------------------------------------------------------------------------------------------

def test_delay_tables_are_the_nov13_live_times():
    for table in (maker_delays.POST_MS_QUANTILES, maker_delays.CANCEL_MS_QUANTILES):
        assert len(table) == 21 and list(table) == sorted(table)
    assert maker_delays.POST_MS_QUANTILES[10] == 34 and maker_delays.CANCEL_MS_QUANTILES[10] == 32
    import random
    rng = random.Random(1)
    draws = [maker_delays.post_s(rng, move_bp=2.0) for _ in range(2000)]
    assert 0.015 < statistics.median(draws) < 0.03      # 34 ms less the 12 ms return leg
    assert maker_delays.OCT28_POST_MS_QUANTILES[10] == 81 and maker_delays.OCT28_POST_MS_QUANTILES[18] == 501


# --- paper FAK delay (shared fill model, research/fill-calibration) ---------------------------------------------------

def test_paper_rule_comes_from_the_lab_strategy_name():
    rule = OrderExecutionService._paper_rule
    assert rule({"strat_name": "btc_lab_staleask_5m"}) == "staleask"
    assert rule({"strat_name": "eth_lab_hourendtk_1h"}) == "hourendtk"
    assert rule({"strat_name": "btc_updown_maker"}) is None and rule({}) is None


def test_a_paper_fak_order_reads_the_book_after_the_live_delay(monkeypatch):
    from _core.trading import fill_model
    ex = OrderExecutionService()
    ex.PAPER_FAK_DELAY = True
    seen = {}
    monkeypatch.setattr(fill_model, "fak_ms", lambda path=None, rng=None: seen.setdefault("path", path) and 50.0)
    ex.future_orders_service = SimpleNamespace(claim_paper_order=lambda order_id, require_unexpired=True: {"id": order_id})
    ex._timed_claim = lambda price_data, fn, order_id: (lambda: fn(order_id))

    async def fill(order_id, order, price_data, active_orders):
        seen["at"] = time.monotonic()
        return {"success": True}

    ex._fill_claimed_paper_order = fill

    async def run():
        t0 = time.monotonic()
        await ex._execute_paper_order("o1", {"strat_name": "btc_lab_staleask_5m"}, None, None)
        return t0

    t0 = asyncio.run(run())
    assert seen["path"] == "staleask" and seen["at"] - t0 >= 0.045
