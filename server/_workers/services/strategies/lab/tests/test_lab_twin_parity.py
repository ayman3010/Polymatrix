"""A paper window of a rule that also runs live keeps the live order rules (research/twin-calibration, Nov 13): a
cancel that finds a fill the quote did not know of places no new bid on that side, so a side fills once."""
import asyncio

from _workers.services.strategies.lab.tests.test_lab import _book, _setup, _turn


def _run(name):
    strat, books, executor, booked, _, start, end = _setup(name)
    places = []
    original_cancel = executor.cancel_resting_order
    original_place = executor.place_resting_order

    async def place(order, price, shares, **kw):
        key = await original_place(order, price, shares, **kw)
        places.append((order["outcome"], price, key))
        return key

    async def cancel_after_a_fill(order, key):
        # A seller hits the Up bid while the cancel is on its way (the paper cancel delay of the bot).
        if order["outcome"] == "up":
            executor.record_market_trade({"asset_id": "UP", "side": "SELL", "price": 0.46, "size": 50})
        return await original_cancel(order, key)

    executor.place_resting_order = place
    executor.cancel_resting_order = cancel_after_a_fill

    async def run():
        books.apply(_book("UP", 0.48, 0.50, bid_size=40.0, ask_size=30.0))
        await _turn(strat, start + 30)
        window = strat._windows[("s1", "c")]
        assert {t: p.price for t, p in window.resting.items()} == {"U": 0.48, "D": 0.5}
        books.apply(_book("UP", 0.47, 0.50, bid_size=40.0, ask_size=30.0))   # the Up best bid moves: re-quote
        await _turn(strat, start + 31)
        return window

    window = asyncio.run(run())
    return window, [p for p in places if p[0] == "up"]


def test_touchprobe_paper_twin_fills_a_side_once():
    window, up_places = _run("eth_lab_touchprobe_5m")
    first_bid = [p for p in window.placements if p.tok == "U"][0]
    assert window.filled("U") == first_bid.shares > 0
    assert len(up_places) == 1 and "U" not in window.resting      # no second Up bid after the found fill


def test_without_the_live_rules_the_paper_step_bids_again(monkeypatch):
    # The step before the fix (a paper-only rule keeps it): the found fill does not stop a new Up bid.
    from _workers.services.strategies import lab_strategy
    monkeypatch.setattr(lab_strategy, "LIVE_MAKER_RULES", frozenset())
    window, up_places = _run("eth_lab_touchprobe_5m")
    assert len(up_places) == 2 and "U" in window.resting


def test_no_paper_bid_asks_for_the_cancels_ahead_model():
    """From 2026-11-15 every paper bid uses the shared fill model (queue share, prints only)."""
    for name, want in (("eth_lab_touchprobe_5m", False), ("btc_lab_protmaker_5m", False)):
        strat, books, executor, booked, _, start, end = _setup(name)
        seen = []
        original_place = executor.place_resting_order

        async def place(order, price, shares, **kw):
            seen.append(kw.get("paper_cancels_ahead", False))
            return await original_place(order, price, shares, **kw)

        executor.place_resting_order = place

        async def run():
            books.apply(_book("UP", 0.48, 0.50, bid_size=40.0, ask_size=30.0))
            await _turn(strat, start + 30)

        asyncio.run(run())
        if seen:
            assert set(seen) == {want}, name
        else:
            assert not want, name
