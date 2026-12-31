"""Protected maker (strategy-lab/mechanism_protected_maker.md): bids at the best bid, never above fair - 2c,
pulled on each Binance update that leaves them stale."""
import asyncio
from types import SimpleNamespace

from _workers.services.strategies.lab import maker_delays, rules
from _workers.services.strategies.lab.tests.test_lab import _book, _setup, _turn


def _signals(fair_up=0.50, move=0.0):
    """Signals stand-in: a fixed fair value (Up) and 1 s Binance move, changed by setting the attributes."""
    sig = SimpleNamespace(fair=fair_up, move=move, fair_calls=[])

    def fair(coin, S, E, t, binance=False, vol_scale=1.0):
        sig.fair_calls.append((binance, vol_scale))
        return sig.fair

    sig.fair_up = fair
    sig.move_bp = lambda coin, t, lookback: sig.move
    sig.record = lambda coin, update: None
    return sig


def _view(sig, up_bid, up_ask, now=100.0, **kw):
    return rules.View(signals=sig, coin="btc", start=0, end=300, now=now, up_bid=up_bid, up_ask=up_ask, **kw)


def test_quotes_the_best_bid_capped_at_fair_minus_2c_on_both_sides():
    sig = _signals(fair_up=0.60)
    assert rules._protmaker(_view(sig, 0.55, 0.56)) == {"U": (0.55, 5.0), "D": (0.38, 5.0)}   # Down fair 0.40
    assert sig.fair_calls[-1] == (True, rules.PROT_VOL_SCALE)
    sig.fair = 0.565
    assert rules._protmaker(_view(sig, 0.55, 0.56)) == {"U": (0.54, 5.0), "D": (0.41, 5.0)}   # floor(0.545)
    sig.fair = 0.95
    assert rules._protmaker(_view(sig, 0.93, 0.94)) == {}               # Up 0.93 over 90c, Down 0.03 under 10c
    sig.fair = None
    assert rules._protmaker(_view(sig, 0.55, 0.56)) == {}


def test_no_bid_on_a_filled_side_a_pulled_side_or_against_the_move():
    sig = _signals(fair_up=0.50)
    view = _view(sig, 0.47, 0.48, filled={"U": 5.0, "D": 0.0})
    assert set(rules._protmaker(view)) == {"D"}                        # one fill per side
    view = _view(sig, 0.47, 0.48, state={"pull_until": {"D": 100.1}})
    assert set(rules._protmaker(view)) == {"U"}                        # Down pulled until 100.1
    sig.move = -2.0
    assert set(rules._protmaker(_view(sig, 0.47, 0.48))) == {"D"}       # a 2 bp drop: no Up bid
    sig.move = 2.5
    assert set(rules._protmaker(_view(sig, 0.47, 0.48))) == {"U"}       # a rise: no Down bid


def test_the_pull_keys_on_the_fair_at_the_placement_and_the_move():
    sig, state = _signals(fair_up=0.60), {}
    rules._protmaker(_view(sig, 0.55, 0.56, state=state))
    assert state["placed"] == {"U": (0.55, 0.60), "D": (0.38, 0.40)}
    rules._protmaker(_view(sig, 0.55, 0.56, state=state))              # same price: the placement fair stays
    assert state["placed"]["U"] == (0.55, 0.60)
    assert rules.protmaker_pull(state, "U", 0.585, 0.0, 100.0) is None   # 1.5c under: keep
    assert rules.protmaker_pull(state, "U", 0.58, 0.0, 100.0) == "fair"  # 2c under: pull
    assert state["pull_until"]["U"] == 100.0 + rules.PROT_REQUOTE_S and "U" not in state["placed"]
    assert rules.protmaker_pull(state, "D", 0.40, 1.9, 100.0) is None
    assert rules.protmaker_pull(state, "D", 0.40, 2.0, 100.0) == "move"  # a 2 bp rise leaves the Down bid stale
    assert rules.protmaker_pull(state, "U", None, -3.0, 100.0) == "move"


def test_rule_band_and_registration():
    rule = rules.MAKER_RULES["protmaker"]
    assert (rule.begin(0, 300), rule.stop(0, 300)) == (20, 270) and rule.on_spot
    assert not any(r.on_spot for name, r in rules.MAKER_RULES.items() if name != "protmaker")
    assert rules.rule_name("btc_lab_protmaker_5m", "_lab_") == "protmaker"


def _paper_delays(monkeypatch, strat, post, cancel):
    monkeypatch.setattr(strat, "PAPER_ORDER_DELAYS", True)
    monkeypatch.setattr(maker_delays, "post_s", lambda rng=None, move_bp=None, rule=None: post)
    monkeypatch.setattr(maker_delays, "cancel_s", lambda rng=None, move_bp=None, rule=None: cancel)


def _spot(t):
    return {"symbol": "btcusdt", "stream": "spot", "source": "binance", "value": 60000.0,
            "timestamp": int(t * 1000) - 100, "received_timestamp": int(t * 1000)}


def test_a_binance_update_pulls_the_stale_bid_at_once_and_a_print_in_the_leg_still_fills(monkeypatch):
    strat, books, executor, booked, _, start, end = _setup("btc_lab_protmaker_5m")
    sig = _signals(fair_up=0.50)
    strat.signals = sig
    _paper_delays(monkeypatch, strat, post=0.0, cancel=0.05)
    t = start + 60
    clock = [t]
    strat._now = lambda: clock[0]

    def update(at):
        clock[0] = at
        strat.record_crypto_price(_spot(at))

    async def run():
        books.apply(_book("UP", 0.47, 0.48))
        await _turn(strat, t)
        window = strat._windows[("s1", "c")]
        assert {k: (p.price, p.shares) for k, p in window.resting.items()} == {"U": (0.47, 5.0), "D": (0.48, 5.0)}
        update(t)                    # nothing stale: no pull
        assert set(window.resting) == {"U", "D"}
        sig.move = -2.5                                        # a drop: the Up bid is stale
        update(t + 0.01)
        assert set(window.resting) == {"D"}                    # out of the window at once
        # A print at the Up bid during the cancel leg fills it, as it would live.
        executor.record_market_trade({"asset_id": "UP", "side": "SELL", "price": 0.46, "size": 50})
        await asyncio.gather(*list(strat._tasks))
        up = [p for p in window.placements if p.tok == "U"]
        assert len(up) == 1 and up[0].filled == 5.0
        sig.move = 0.0
        await _turn(strat, t + 0.1)                            # Up is filled: no new Up bid
        assert set(window.resting) == {"D"}
        sig.fair = 0.515                                       # Down fair 0.485: 1.5c under 0.50, keep
        update(t + 0.2)
        assert set(window.resting) == {"D"}
        sig.fair = 0.52                                        # Down fair 0.48: 2c under, pull
        update(t + 0.3)
        assert window.resting == {}
        await asyncio.gather(*list(strat._tasks))
        await _turn(strat, t + 0.4)                            # inside the 250 ms after the pull: no bid
        assert window.resting == {}
        await _turn(strat, t + 0.6)                            # pull over: Down bids again, at fair - 2c (0.46)
        assert {k: p.price for k, p in window.resting.items()} == {"D": 0.46}
        await _turn(strat, end - 30)
        return window

    window = asyncio.run(run())
    assert window.done and window.resting == {} and [oid for oid, _ in booked] == ["u1"]


def test_no_pull_in_the_last_second_before_the_stop():
    strat, books, _, _, _, start, end = _setup("btc_lab_protmaker_5m")
    sig = _signals(fair_up=0.50)
    strat.signals = sig

    async def run():
        books.apply(_book("UP", 0.47, 0.48))
        strat._now = lambda: end - 30.5
        await _turn(strat, end - 30.5)
        window = strat._windows[("s1", "c")]
        sig.move = -3.0
        strat.record_crypto_price(_spot(end - 30.5))
        return window

    window = asyncio.run(run())
    assert set(window.resting) == {"U", "D"}                 # the close at the stop cancels them


def test_a_bid_keeps_its_price_while_within_1c_of_its_target_and_under_the_cap():
    sig, state = _signals(fair_up=0.60), {}
    assert rules._protmaker(_view(sig, 0.55, 0.56, state=state))["U"] == (0.55, 5.0)
    assert rules._protmaker(_view(sig, 0.56, 0.57, state=state))["U"] == (0.55, 5.0)   # best bid up 1c: keep
    assert state["placed"]["U"] == (0.55, 0.60)
    assert rules._protmaker(_view(sig, 0.57, 0.58, state=state))["U"] == (0.57, 5.0)   # 2c under: join the best bid
    assert rules._protmaker(_view(sig, 0.56, 0.57, state=state))["U"] == (0.57, 5.0)   # best bid 1c under ours: keep
    assert rules._protmaker(_view(sig, 0.55, 0.56, state=state))["U"] == (0.55, 5.0)   # 2c under ours: follow it down
    assert rules._protmaker(_view(sig, 0.57, 0.58, state=state))["U"] == (0.57, 5.0)
    sig.fair = 0.585                                                    # cap 0.56: the 0.57 bid is over it
    assert rules._protmaker(_view(sig, 0.57, 0.58, state=state))["U"] == (0.56, 5.0)
    sig.fair = 0.595                                                    # cap 0.57, target 0.57: 0.56 is 1c under, keep
    assert rules._protmaker(_view(sig, 0.57, 0.58, state=state))["U"] == (0.56, 5.0)


# --- live maker probe (strategy-lab/live_plan_2026-10-28.md) ---------------------------------------------------


class _LiveExecutor:
    """Stand-in for the live resting-order path: records each call; fills and refusals are set by the test."""

    def __init__(self, cancel_wait=None):
        self.calls, self.matched, self.refuse, self.seq = [], {}, False, 0
        self.cancel_wait = cancel_wait          # an asyncio.Event a cancel waits on (a slow cancel), or None

    async def place_resting_order(self, row, price, shares):
        self.calls.append(("place", row["id"], price, shares))
        if self.refuse:
            return None
        self.seq += 1
        return f"live-{self.seq}"

    async def resting_order_matched(self, row, key):
        self.calls.append(("poll", key))
        return self.matched.get(key, 0.0)

    async def cancel_resting_order(self, row, key):
        self.calls.append(("cancel", key))
        if self.cancel_wait is not None:
            await self.cancel_wait.wait()
        return self.matched.get(key, 0.0)

    async def record_resting_fills(self, order_id, row, fills, active_orders=None):
        self.calls.append(("book", order_id, tuple(fills)))
        return True


def _live(cancel_wait=None):
    strat, books, _, _, _, start, end = _setup("btc_lab_protmaker_5m", live=True)
    executor = _LiveExecutor(cancel_wait)
    strat.monitor_service.resting_order_executor = executor
    sig = _signals(fair_up=0.50)
    strat.signals = sig
    return strat, books, executor, sig, start, end


def test_live_protmaker_window_quotes_and_other_lab_makers_stay_paper_only():
    from _workers.services.strategies.lab_strategy import LIVE_RULES
    assert "protmaker" in LIVE_RULES and "pairladder" not in LIVE_RULES and "spot10" not in LIVE_RULES
    strat, books, executor, _, start, end = _live()

    async def run():
        books.apply(_book("UP", 0.47, 0.48))
        await _turn(strat, start + 60)
        return strat._windows[("s1", "c")]

    window = asyncio.run(run())
    assert not window.done and {k: p.key for k, p in window.resting.items()} == {"U": "live-1", "D": "live-2"}


def test_live_pull_cancels_at_once_without_the_paper_leg(monkeypatch):
    strat, books, executor, sig, start, end = _live()
    _paper_delays(monkeypatch, strat, post=10.0, cancel=10.0)   # a paper delay this long would show up as a hang
    t = start + 60
    strat._now = lambda: t + 0.01

    async def run():
        books.apply(_book("UP", 0.47, 0.48))
        await _turn(strat, t)
        sig.move = -2.5
        strat.record_crypto_price(_spot(t + 0.01))
        await asyncio.wait_for(asyncio.gather(*list(strat._tasks)), timeout=1.0)

    asyncio.run(run())
    assert ("cancel", "live-1") in executor.calls


def test_live_fills_are_read_at_most_every_poll_interval():
    strat, books, executor, _, start, end = _live()
    t = start + 60

    async def run():
        books.apply(_book("UP", 0.47, 0.48))
        await _turn(strat, t)                                # places both bids
        for k in range(1, 10):                               # 0.1 s turns for 0.9 s
            await _turn(strat, t + 0.1 * k)

    asyncio.run(run())
    polls = [c for c in executor.calls if c[0] == "poll" and c[1] == "live-1"]
    assert len(polls) == 2                                   # at t + 0.1 and t + 0.6 (every 0.5 s), not 9 times


def test_live_cancel_that_finds_a_fill_does_not_place_again_on_that_side():
    strat, books, executor, sig, start, end = _live()
    t = start + 60

    async def run():
        books.apply(_book("UP", 0.47, 0.48))
        await _turn(strat, t)
        await _turn(strat, t + 0.1)                          # first poll of both bids: nothing matched
        executor.matched["live-1"] = 5.0                     # the Up bid fills between two polls
        books.apply(_book("UP", 0.45, 0.46))                 # the best bid moves 2c: the quote moves the Up bid
        await _turn(strat, t + 0.2)                          # not polled yet: the cancel finds the fill
        await _turn(strat, t + 0.3)
        await _turn(strat, t + 0.9)
        return strat._windows[("s1", "c")]

    window = asyncio.run(run())
    up_places = [c for c in executor.calls if c[0] == "place" and c[1] == "u1"]
    assert len(up_places) == 1 and "U" not in window.resting and window.filled("U") == 5.0


def test_live_a_stale_matched_read_never_lowers_a_fill_so_the_side_is_not_bid_again():
    """Oct 28 live probe: a fill poll sent before the fill came back with 0 after a pull's cancel had read the fill;
    the side looked empty and was bid and filled again."""
    strat, books, executor, sig, start, end = _live()
    t = start + 60
    strat._now = lambda: t + 0.15
    gate = asyncio.Event()
    read = executor.resting_order_matched

    async def slow_poll(row, key):
        value = await read(row, key)                         # the value when the read left
        if key == "live-1":
            await gate.wait()
        return value

    async def run():
        books.apply(_book("UP", 0.47, 0.48))
        await _turn(strat, t)
        executor.resting_order_matched = slow_poll
        turn = asyncio.ensure_future(strat.on_clock(t + 0.1))   # its Up poll reads 0 and waits
        await asyncio.sleep(0)
        executor.matched["live-1"] = 5.0                     # the Up bid fills
        sig.move = -2.5
        strat.record_crypto_price(_spot(t + 0.15))           # pull Up: its cancel reads the fill
        sig.move = 0.0
        for _ in range(50):                                  # the pull's cancel runs and reads the fill
            await asyncio.sleep(0)
        assert ("cancel", "live-1") in executor.calls
        gate.set()
        await asyncio.wait_for(turn, timeout=1.0)            # the stale 0 comes back
        await asyncio.wait_for(asyncio.gather(*list(strat._tasks)), timeout=1.0)
        executor.resting_order_matched = read
        for k in range(5, 15):
            await _turn(strat, t + 0.1 * k)
        return strat._windows[("s1", "c")]

    window = asyncio.run(run())
    assert window.filled("U") == 5.0
    assert len([c for c in executor.calls if c[0] == "place" and c[1] == "u1"]) == 1


def test_live_side_stays_blocked_after_a_confirmed_cancel_until_a_fill_read_succeeds():
    """A pull's cancel is confirmed but its fill read fails (or the order record lags the match): the side is bid
    again only after a later read, which here finds the fill, so it is never bid again."""
    strat, books, executor, sig, start, end = _live()
    t = start + 60
    strat._now = lambda: t + 0.15
    ok = {"read": True}
    executor.matched_read_ok = lambda key: ok["read"]

    async def run():
        books.apply(_book("UP", 0.47, 0.48))
        await _turn(strat, t)
        ok["read"] = False                                   # the reads fail from now on, and see no fill
        sig.move = -2.5
        strat.record_crypto_price(_spot(t + 0.15))           # pull Up: confirmed cancel, fill read failed
        sig.move = 0.0
        await asyncio.gather(*list(strat._tasks))
        for k in range(2, 10):                               # requote time passed; no read succeeded
            await _turn(strat, t + 0.1 * k)
        blocked = len([c for c in executor.calls if c[0] == "place" and c[1] == "u1"])
        executor.matched["live-1"] = 5.0                     # the fill shows on the next read
        ok["read"] = True
        for k in range(10, 16):
            await _turn(strat, t + 0.1 * k)
        return strat._windows[("s1", "c")], blocked

    window, blocked = asyncio.run(run())
    assert blocked == 1 and window.filled("U") == 5.0
    assert len([c for c in executor.calls if c[0] == "place" and c[1] == "u1"]) == 1
    assert not window.state.get("verify")


def test_live_dust_left_on_a_filled_bid_does_not_block_the_side():
    """The exchange matches 4.99 of 5 shares and answers not_canceled for the rest: that bid is filled, not stuck."""
    strat, books, executor, sig, start, end = _live()
    executor.cancel_confirmed = lambda key: False
    t = start + 60

    async def run():
        books.apply(_book("UP", 0.47, 0.48))
        await _turn(strat, t)
        executor.matched["live-1"] = 4.992
        await _turn(strat, t + 0.1)
        await _turn(strat, t + 0.2)
        return strat._windows[("s1", "c")]

    window = asyncio.run(run())
    assert "U" not in window.state.get("stuck", {}) and "U" not in window.resting
    assert len([c for c in executor.calls if c[0] == "place" and c[1] == "u1"]) == 1


def test_live_no_new_bid_on_a_side_while_its_pull_is_in_flight():
    gate = asyncio.Event()
    strat, books, executor, sig, start, end = _live(cancel_wait=gate)
    t = start + 60
    strat._now = lambda: t + 0.01

    async def run():
        books.apply(_book("UP", 0.47, 0.48))
        await strat.on_clock(t)
        await asyncio.sleep(0)
        sig.move = -2.5
        strat.record_crypto_price(_spot(t + 0.01))           # pull Up: the cancel waits on the gate
        sig.move = 0.0
        for k in range(1, 6):                                 # 0.1 to 0.5 s later: the requote time has passed
            await strat.on_clock(t + 0.3 + 0.1 * k)
            await asyncio.sleep(0)
        placed_while_cancelling = [c for c in executor.calls if c[0] == "place" and c[1] == "u1"]
        gate.set()
        await asyncio.gather(*list(strat._tasks))
        for k in range(10, 14):                               # the fill read LIVE_VERIFY_S after the cancel, then the bid
            await _turn(strat, t + 0.1 * k)
        return placed_while_cancelling

    placed_while_cancelling = asyncio.run(run())
    assert len(placed_while_cancelling) == 1                  # only the first bid
    assert len([c for c in executor.calls if c[0] == "place" and c[1] == "u1"]) == 2   # requoted after the cancel


def test_live_guard_stops_bids_after_refusals_in_a_row():
    strat, books, executor, _, start, end = _live()
    executor.refuse = True
    t = start + 60

    async def run():
        books.apply(_book("UP", 0.47, 0.48))
        for k in range(20):
            await _turn(strat, t + 0.1 * k)
        return strat._windows[("s1", "c")]

    window = asyncio.run(run())
    places = [c for c in executor.calls if c[0] == "place"]
    assert len(places) == strat.LIVE_MAX_FAILS and "refused" in window.state["live_guard"]


def test_live_guard_caps_the_bids_of_a_window(monkeypatch):
    strat, books, executor, sig, start, end = _live()
    monkeypatch.setattr(strat, "LIVE_MAX_PLACES", 4)
    t = start + 60

    async def run():
        for k in range(40):                                   # the best bid moves 2c every turn: new bids
            bid = 0.40 + 0.02 * (k % 2)
            books.apply(_book("UP", bid, bid + 0.01))
            await _turn(strat, t + 0.1 * k)
        return strat._windows[("s1", "c")]

    window = asyncio.run(run())
    assert len([c for c in executor.calls if c[0] == "place"]) == 4 and "bids placed" in window.state["live_guard"]


def test_live_unconfirmed_cancel_blocks_the_side_and_is_retried_and_the_close_waits():
    strat, books, executor, sig, start, end = _live()
    confirmed = {"ok": False}
    executor.cancel_confirmed = lambda key: confirmed["ok"]
    t = start + 60

    async def run():
        books.apply(_book("UP", 0.47, 0.48))
        await _turn(strat, t)
        books.apply(_book("UP", 0.44, 0.45))                 # the Up quote moves: its cancel is unconfirmed
        await _turn(strat, t + 0.1)
        window = strat._windows[("s1", "c")]
        assert set(window.state["stuck"]) == {"U"} and set(window.resting) == {"D"}
        for k in range(2, 12):                               # no new bid while stuck; cancels retried every 0.5 s
            await _turn(strat, t + 0.1 * k)
        assert len([c for c in executor.calls if c[0] == "place"]) == 2
        retries = len([c for c in executor.calls if c[0] == "cancel"])
        assert retries >= 3
        await _turn(strat, end - 30)                          # the close waits for the unconfirmed cancels
        assert not window.done
        confirmed["ok"] = True
        await _turn(strat, end - 29)
        return window

    window = asyncio.run(run())
    assert window.done and not window.state["stuck"]


def test_live_close_gives_up_waiting_after_the_close_wait():
    strat, books, executor, sig, start, end = _live()
    executor.cancel_confirmed = lambda key: False
    t = start + 60

    async def run():
        books.apply(_book("UP", 0.47, 0.48))
        await _turn(strat, t)
        await _turn(strat, end - 30)
        window = strat._windows[("s1", "c")]
        assert not window.done
        await _turn(strat, end - 30 + strat.LIVE_CLOSE_WAIT_S + 0.1)
        return window

    assert asyncio.run(run()).done
