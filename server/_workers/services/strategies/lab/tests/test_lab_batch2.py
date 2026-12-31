"""Batch 2 of the lab (Oct 13): the rules from the "New strategy ideas" file merged with this thread's list."""
import asyncio
import logging
from datetime import datetime, timezone

from _workers.services.strategies.lab import rules
from _workers.services.strategies.lab.signals import Signals
from _workers.services.strategies.lab.tests.test_lab import _FLAT, _book, _chainlink, _hour_view, _setup, _spot, _turn


def _view(up_bid, up_ask, **kw):
    return rules.View(signals=Signals(), coin="btc", start=0, end=900, now=300, up_bid=up_bid, up_ask=up_ask, **kw)


def _at(*ymdh):
    return int(datetime(*ymdh, tzinfo=timezone.utc).timestamp())


def test_trailing_takes_the_side_asked_30_to_45c_in_the_middle_of_the_window():
    assert rules._trailing(_view(0.39, 0.40)) == "U"
    assert rules._trailing(_view(0.55, 0.56)) == "D"                   # Down asks 0.45
    assert rules._trailing(_view(0.50, 0.51)) is None
    assert rules._trailing(_view(0.28, 0.29)) is None                  # cheaper than 30c
    rule = rules.TAKER_RULES["trailing"]
    assert (rule.begin(0, 900), rule.stop(0, 900), rule.begin(0, 300), rule.stop(0, 300)) == (120, 720, 40, 240)


def test_trailbid_rests_one_clip_at_the_best_bid_10_to_45c_and_pulls_after_a_move_against_it():
    assert rules._trailbid(_view(0.30, 0.31)) == {"U": (0.30, 16.66)}
    assert rules._trailbid(_view(0.65, 0.66)) == {"D": (0.34, 14.7)}
    assert rules._trailbid(_view(0.50, 0.51)) == {}
    assert rules._trailbid(_view(0.30, 0.31, filled={"U": 16.66, "D": 0.0})) == {"U": (0.30, 0.0)}   # the clip is full
    sig = Signals()
    _spot(sig, "btc", [(t, 60000.0) for t in range(80, 100)] + [(t, 60000.0 * 1.0003) for t in range(100, 112)])
    view = rules.View(signals=sig, coin="btc", start=0, end=900, now=100.5, up_bid=0.65, up_ask=0.66)
    assert rules._trailbid(view) == {}                                  # +3 bp in 10 s: the Down bid is stale
    view.now = 111
    assert rules._trailbid(view) == {"D": (0.34, 14.7)}                 # the pull is over, the move is old


def _alt_signals(btc_bp, own_bp=0.0):
    sig = Signals()
    _spot(sig, "btc", [(t, 60000.0) for t in range(80, 100)] + [(100, 60000.0 * (1 + btc_bp / 1e4))])
    # ETH: 0.3 bp up and down each second (median 10 s move about 0.6 bp), then its own move at 100.
    _spot(sig, "eth", [(t, 3000.0 * (1 + (3e-5 if t % 2 else 0))) for t in range(-100, 100)]
          + [(100, 3000.0 * (1 + own_bp / 1e4))])
    return sig


def test_btclead_bids_on_an_alt_after_a_btc_move_while_the_alt_is_still():
    def quote(coin, btc_bp, own_bp=0.0, **kw):
        view = rules.View(signals=_alt_signals(btc_bp, own_bp), coin=coin, start=0, end=300, now=100.5,
                          up_bid=0.55, up_ask=0.56, **kw)
        return rules._btclead(view)

    assert quote("eth", 3.0) == {"U": (0.55, 9.09)}
    assert quote("eth", -3.0) == {"D": (0.44, 11.36)}
    assert quote("eth", 2.0) == {}                                      # the BTC move is under 2.2 bp
    assert quote("eth", 3.0, own_bp=3.0) == {}                          # ETH already moved: its book repriced
    assert quote("eth", 3.0, filled={"U": 9.09, "D": 0.0}) == {"U": (0.55, 0.0)}
    assert quote("btc", 3.0) == {}                                      # BTC itself: spot10 covers it
    assert quote("sol", 3.0) == {}                                      # no SOL feed: no own move to check


def test_hour_end_game_rules_skip_weekends_and_the_quiet_hours():
    assert rules.hour_window_allowed(_at(2026, 10, 13, 14))             # Tuesday 14:00 UTC
    assert rules.hour_window_allowed(_at(2026, 10, 13, 6))
    assert rules.hour_window_allowed(_at(2026, 10, 16, 23))             # Friday evening
    assert not rules.hour_window_allowed(_at(2026, 10, 13, 5))
    assert not rules.hour_window_allowed(_at(2026, 10, 17, 14))         # Saturday
    assert not rules.hour_window_allowed(_at(2026, 10, 18, 14))         # Sunday
    for start, want in ((_at(2026, 10, 13, 14), {"D": (0.92, 5.43)}), (_at(2026, 10, 17, 14), {})):
        view = rules.View(signals=Signals(), coin="btc", start=start, end=start + 3600, now=start + 3550,
                          up_bid=0.07, up_ask=0.08)
        assert rules._hourfav(view) == want


def test_hourend_buys_the_decided_side_in_the_last_10_s():
    start = _at(2026, 10, 13, 14)
    end = start + 3600
    sig, state = Signals(), {}
    _spot(sig, "btc", [(t, 60000.0) for t in range(start - 5, start + 10)])
    early = rules.View(signals=sig, coin="btc", start=start, end=end, now=start + 5, up_bid=0.50, up_ask=0.51,
                       state=state)
    assert rules._hourend(early) is None and state["open"] == 60000.0  # the candle open is kept
    # +5 bp over the hour with 0.3 bp noise: with 5 s left, Up is (almost) certain.
    _spot(sig, "btc", [(t, 60030.0 * (1 + (3e-5 if t % 2 else 0))) for t in range(end - 300, end - 4)])

    def decide(up_bid, up_ask, now=end - 5):
        return rules._hourend(rules.View(signals=sig, coin="btc", start=start, end=end, now=now,
                                         up_bid=up_bid, up_ask=up_ask, state=state))

    assert decide(0.97, 0.98) == "U"
    assert decide(0.98, 0.99) is None                                   # 1c under 99c does not pay the margin
    assert decide(0.02, 0.03) is None                                   # Down asks 0.98 but loses
    assert decide(0.97, 0.98, now=end - 20) is None                     # not in the last 10 s yet
    saturday = _at(2026, 10, 17, 14)
    weekend = rules.View(signals=sig, coin="btc", start=saturday, end=saturday + 3600, now=saturday + 3595,
                         up_bid=0.97, up_ask=0.98, state=dict(state))
    assert rules._hourend(weekend) is None


def test_lastprint_takes_a_decided_window_at_any_ask_the_fee_allows():
    S, E = 10_000, 10_300
    sig = Signals()      # spot 30 USD above the strike; the reports through E-4 are in (received by E-3)
    _chainlink(sig, "btc", range(S - 400, E - 3), lambda s: 60000 + (s % 2) + (30 if s > S else 0),
               twap=lambda s: 60000.5)
    _spot(sig, "btc", [(t, 60030.0) for t in range(E - 20, E)])

    def decide(up_bid, up_ask, signals=sig):
        return rules._lastprint(rules.View(signals=signals, coin="btc", start=S, end=E, now=E - 2.5,
                                           up_bid=up_bid, up_ask=up_ask))

    assert decide(0.98, 0.99) == "U"
    assert decide(0.99, 0.995) == "U"                                   # 0.5c pays the fee at 99.5c
    assert decide(0.995, 0.996) is None                                 # above the cap
    assert decide(0.01, 0.02) is None                                   # Down asks 0.98 but loses
    flat = Signals()
    _chainlink(flat, "btc", range(S - 400, E - 3), lambda s: 60000 + (s % 2), twap=lambda s: 60000.5)
    _spot(flat, "btc", [(t, 60000.5) for t in range(E - 20, E)])
    assert decide(0.98, 0.99, signals=flat) is None                     # still undecided
    rule = rules.TAKER_RULES["lastprint"]
    assert (rule.begin(0, 300), rule.stop(0, 300)) == (297, 299.5)


def test_scratch_names_the_other_side_when_a_filled_leg_is_3c_under_water():
    view = _view(0.45, 0.46, filled={"U": 10.41, "D": 0.0}, paid={"U": 0.48, "D": None})
    assert rules._scratch(view) == ("D", 10.41)
    view = _view(0.46, 0.47, filled={"U": 10.41, "D": 0.0}, paid={"U": 0.48, "D": None})
    assert rules._scratch(view) is None                                 # only 2c under
    view = _view(0.45, 0.46, filled={"U": 10.41, "D": 5.0}, paid={"U": 0.48, "D": 0.47})
    assert rules._scratch(view) is None                                 # the other row has a fill: it keeps it
    view = _view(0.60, 0.61, filled={"U": 0.0, "D": 10.0}, paid={"U": None, "D": 0.43})
    assert rules._scratch(view) == ("U", 10.0)                          # Down bid 0.39, paid 0.43
    assert rules._scratch(_view(0.45, 0.46)) is None


def test_deepscratch_window_closes_a_losing_leg_at_the_ask_and_quotes_no_more():
    strat, books, executor, booked, taken, start, end = _setup("btc_lab_deepscratch_15m", minutes=15)

    async def run():
        books.apply(_book("UP", 0.50, 0.51))
        await _turn(strat, start + 100)
        window = strat._windows[("s1", "c")]
        assert {t: p.price for t, p in window.resting.items()} == {"U": 0.48, "D": 0.47}
        executor.record_market_trade({"asset_id": "UP", "side": "SELL", "price": 0.47, "size": 50})
        await _turn(strat, start + 101)
        assert window.filled("U") == 10.41 and set(window.resting) == {"D"}
        books.apply(_book("UP", 0.46, 0.47))                          # 2c under the 0.48 paid: hold
        await _turn(strat, start + 102)
        assert set(window.resting) == {"D"} and taken == []
        books.apply(_book("UP", 0.45, 0.46))                          # 3c under: buy Down at its ask
        await _turn(strat, start + 103)
        assert window.resting == {} and window.state["scratched"]
        books.apply(_book("UP", 0.50, 0.51))
        await _turn(strat, start + 104)                               # no quotes after the scratch
        assert window.resting == {}
        await _turn(strat, end - 75)
        return window

    window = asyncio.run(run())
    assert [(oid, round(price, 2)) for oid, price, _ in taken] == [("d1", 0.55)]
    assert window.rows["D"]["order_size_usdc"] == round(10.41 * 0.55, 4)
    assert window.done and [oid for oid, _ in booked] == ["u1"]


def test_nested_takes_the_15m_side_the_5m_book_overprices():
    peer = rules.Peer(up_bid=0.60, up_ask=0.61, k_outer=60000.0, k_inner=60010.0)
    assert rules.nested_side(peer) == "U"                               # K15 <= K5: Up in 5m implies Up in 15m
    assert rules._nested(_view(0.54, 0.55, peer=peer)) == "U"           # 0.60 - 0.55 - fee >= 1c
    assert rules._nested(_view(0.58, 0.59, peer=peer)) is None
    assert rules._nested(_view(0.54, 0.55)) is None                     # no 5m market in view
    peer = rules.Peer(up_bid=0.60, up_ask=0.61, k_outer=60010.0, k_inner=60000.0)
    assert rules.nested_side(peer) == "D"                               # K15 > K5: Down in 5m implies Down in 15m
    assert rules._nested(_view(0.64, 0.65, peer=peer)) == "D"           # Down asks 0.36, the 5m Down bid is 0.39
    assert rules._nested(_view(0.62, 0.63, peer=peer)) is None
    assert rules._nested(_view(0.54, 0.55, peer=rules.Peer(0.60, 0.61, None, 60000.0))) is None
    rule = rules.TAKER_RULES["nested"]
    assert (rule.begin(0, 900), rule.stop(0, 900), rule.inputs) == (605, 897, frozenset({"peer"}))


def test_nested_fair_value_moves_the_5m_mid_by_the_strike_gap():
    view = _hour_view(_FLAT, 4000, start=3400, end=4300)              # sigma over 258 s: about 4.8 bp
    same = rules.Peer(up_bid=0.50, up_ask=0.51, k_outer=60000.0, k_inner=60000.0)
    assert abs(rules.nested_fair_up(view, same) - 0.505) < 1e-6
    above = rules.Peer(up_bid=0.50, up_ask=0.51, k_outer=60000.0, k_inner=60060.0)   # K5 10 bp above K15
    assert rules.nested_fair_up(view, above) > 0.95
    below = rules.Peer(up_bid=0.50, up_ask=0.51, k_outer=60060.0, k_inner=60000.0)
    assert rules.nested_fair_up(view, below) < 0.05
    assert rules.nested_fair_up(view, rules.Peer(None, 0.51, 60000.0, 60000.0)) is None
    # 2 bp above: fair Up about 0.665. Up bids 2c under fair, capped at the best bid; Down bids 2c under 0.335.
    view.peer = rules.Peer(up_bid=0.50, up_ask=0.51, k_outer=60000.0, k_inner=60012.0)
    assert rules._nestbid(view) == {"U": (0.50, 10.0), "D": (0.31, 16.12)}
    view.peer = None
    assert rules._nestbid(view) == {}


def test_nested_window_reads_the_5m_market_from_the_monitor_rows_and_the_strikes():
    strat, books, executor, booked, taken, start, end = _setup("btc_lab_nested_15m", minutes=15)
    inner = end - 300

    def row(oid, outcome, token):
        return {"id": oid, "outcome": outcome, "token_id": token, "status": "pending", "strat_id": "s9",
                "strat_name": "btc_lab_spot10_5m", "market_slug": f"btc-updown-5m-{inner}", "order_size_usdc": 5.0}

    strat.monitor_service.active_orders["c5"] = {"UP5": [row("u5", "up", "UP5")], "DN5": [row("d5", "down", "DN5")]}
    # Strikes: the 15m TWAP at the start is 60000, the 5m TWAP 60010: Up in 5m implies Up in 15m.
    _chainlink(strat.signals, "btc", [start, inner], 60000.0, twap=lambda s: 60000.0 if s == start else 60010.0)

    async def run():
        books.apply(_book("UP", 0.54, 0.55))
        books.apply(_book("UP5", 0.60, 0.61))
        await _turn(strat, end - 294)                                 # the 5m Up bid 0.60 bounds the 15m Up ask
        await _turn(strat, end - 293.5)
        return strat._windows[("s1", "c")]

    window = asyncio.run(run())
    assert window.done and [(oid, price) for oid, price, _ in taken] == [("u1", 0.55)]
    assert strat._peer_tokens == {f"btc-updown-5m-{inner}": ("UP5", "DN5")}


def test_microbid_joins_the_bid_only_with_buy_pressure_in_the_queue():
    def quote(bid_size, ask_size, **kw):
        return rules._microbid(_view(0.50, 0.51, up_bid_size=bid_size, up_ask_size=ask_size, **kw))

    assert quote(300.0, 100.0) == {"U": (0.50, 10.0), "D": (0.48, 10.41)}    # Up queue larger: join the Up bid
    assert quote(100.0, 300.0) == {"U": (0.49, 10.2), "D": (0.49, 10.2)}     # Down queue larger: join Down
    assert quote(None, None) == {}
    assert quote(300.0, 100.0, filled={"U": 10.0, "D": 0.0}) == {"D": (0.48, 10.41)}   # one open clip
    wide = rules.View(signals=Signals(), coin="btc", start=0, end=300, now=100, up_bid=0.85, up_ask=0.86,
                      up_bid_size=100.0, up_ask_size=100.0)
    assert rules._microbid(wide) == {}                                  # outside the 20 to 80c band


def test_microbid_window_reads_the_queue_sizes_from_the_book():
    strat, books, executor, booked, _, start, end = _setup("btc_lab_microbid_5m")

    async def run():
        books.apply(_book("UP", 0.50, 0.51, bid_size=300, ask_size=100))
        await _turn(strat, start + 20)
        window = strat._windows[("s1", "c")]
        assert {t: p.price for t, p in window.resting.items()} == {"U": 0.50, "D": 0.48}
        books.apply(_book("UP", 0.50, 0.51, bid_size=100, ask_size=300))
        await _turn(strat, start + 21)
        assert {t: p.price for t, p in window.resting.items()} == {"U": 0.49, "D": 0.49}
        await _turn(strat, end - 75)
        return window

    window = asyncio.run(run())
    assert window.done and booked == []


def test_a_maker_window_that_starts_after_its_stop_books_nothing_and_logs_no_close(caplog):
    strat, books, executor, booked, _, start, end = _setup("btc_lab_prewindow_15m", minutes=15)

    async def run():
        books.apply(_book("UP", 0.50, 0.51))
        with caplog.at_level(logging.INFO):
            await _turn(strat, start + 10)                        # the monitor restarted after the stop
        return strat._windows[("s1", "c")]

    window = asyncio.run(run())
    assert window.done and window.placements == [] and booked == []
    assert "closed:" not in caplog.text and "ended before its first tick" in caplog.text
