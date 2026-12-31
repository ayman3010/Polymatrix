"""Batch 3 of the lab (Oct 14): variants from the one-day ranking (strategy-lab/ranking_2026-10-14.md)."""
import asyncio

from _workers.services.strategies.lab import rules
from _workers.services.strategies.lab.signals import Signals
from _workers.services.strategies.lab.tests.test_lab import _book, _chainlink, _setup, _spot, _turn


def _view(up_bid, up_ask, **kw):
    return rules.View(signals=Signals(), coin="btc", start=0, end=900, now=300, up_bid=up_bid, up_ask=up_ask, **kw)


def _moved(move_bp, up_bid, up_ask, **kw):
    """A view at t = 100.5 after a Binance move of `move_bp` over the last second (flat before)."""
    sig = Signals()
    _spot(sig, "btc", [(t, 60000.0) for t in range(80, 100)] + [(100, 60000.0 * (1 + move_bp / 1e4))])
    return rules.View(signals=sig, coin="btc", start=0, end=900, now=100.5, up_bid=up_bid, up_ask=up_ask, **kw)


FAV = {"min_bid_cents": 55}                          # the old spot10fav


def test_spot10fav_bids_only_when_the_favoured_side_is_bid_55c_or_more():
    assert rules._spot10(_moved(3.0, 0.55, 0.56, params=FAV)) == {"U": (0.55, 9.09)}
    assert rules._spot10(_moved(3.0, 0.54, 0.55)) == {"U": (0.54, rules.clip_shares(5.0, 0.54))}
    assert rules._spot10(_moved(3.0, 0.54, 0.55, params=FAV)) == {}             # the favoured side is bid under 55c
    assert rules._spot10(_moved(-3.0, 0.55, 0.56, params=FAV)) == {}            # Down is bid 0.44
    assert rules._spot10(_moved(-3.0, 0.43, 0.44, params=FAV)) == {"D": (0.56, rules.clip_shares(5.0, 0.56))}
    assert rules._spot10(_moved(2.0, 0.55, 0.56, params=FAV)) == {}             # no move above the 90th percentile


def test_microfav_quotes_only_the_side_whose_microprice_is_55c_or_more():
    def fav(up_bid, up_ask, bid_size, ask_size):
        return rules._microbid(_view(up_bid, up_ask, up_bid_size=bid_size, up_ask_size=ask_size,
                                     params={"fav_only": 1}))

    assert fav(0.50, 0.51, 300.0, 100.0) == {}                          # both microprices under 55c
    assert fav(0.60, 0.61, 300.0, 100.0) == {"U": (0.60, rules.clip_shares(5.0, 0.60))}   # micro 0.6075: Up only
    assert fav(0.40, 0.41, 300.0, 100.0) == {"D": (0.58, rules.clip_shares(5.0, 0.58))}   # Down micro 0.5925
    base = rules._microbid(_view(0.60, 0.61, up_bid_size=300.0, up_ask_size=100.0))
    assert base == {"U": (0.60, rules.clip_shares(5.0, 0.60)), "D": (0.38, rules.clip_shares(5.0, 0.38))}
    assert fav(0.60, 0.61, 300.0, 100.0, ) == {"U": base["U"]}


def _after(twap_before, twap_at):
    """Signals with the TWAP strikes of the previous window and this one; the window starts at S."""
    sig, S = Signals(), 10_000
    _chainlink(sig, "btc", range(S - 400, S + 10), 60000.0, twap=lambda s: twap_at if s >= S else twap_before)
    return sig, S


def test_reversebid_rests_one_clip_at_the_best_bid_of_the_previous_loser():
    sig, S = _after(60000.0, 59990.0)                                   # the previous window closed Down
    view = rules.View(signals=sig, coin="btc", start=S, end=S + 300, now=S + 5, up_bid=0.40, up_ask=0.41)
    assert rules._reversebid(view) == {"U": (0.40, rules.clip_shares(5.0, 0.40))}
    view.up_bid, view.up_ask = 0.28, 0.29                               # bid under 30c
    assert rules._reversebid(view) == {}
    view.up_bid, view.up_ask = 0.71, 0.72                               # bid over 70c
    assert rules._reversebid(view) == {}
    sig, S = _after(60000.0, 60010.0)                                   # the previous window closed Up
    view = rules.View(signals=sig, coin="btc", start=S, end=S + 300, now=S + 5, up_bid=0.40, up_ask=0.41)
    assert rules._reversebid(view) == {"D": (0.59, rules.clip_shares(5.0, 0.59))}
    blank = rules.View(signals=Signals(), coin="btc", start=S, end=S + 300, now=S + 5, up_bid=0.40, up_ask=0.41)
    assert rules._reversebid(blank) == {}                               # no strikes: no previous result
    rule = rules.MAKER_RULES["reversebid"]
    assert (rule.begin(0, 300), rule.stop(0, 300)) == (5, 60)


def test_reversebid_is_pulled_for_10_s_after_a_binance_move_against_it():
    sig, S = _after(60000.0, 59990.0)                                   # Up lost: bid Up
    _spot(sig, "btc", [(t, 60000.0) for t in range(S - 20, S)] + [(t, 60000.0 * (1 - 0.0003)) for t in range(S, S + 30)])
    view = rules.View(signals=sig, coin="btc", start=S, end=S + 300, now=S + 5, up_bid=0.40, up_ask=0.41)
    assert rules._reversebid(view) == {}                                # a 3 bp drop in 10 s: the Up bid is stale
    view.now = S + 20
    assert rules._reversebid(view) == {"U": (0.40, rules.clip_shares(5.0, 0.40))}   # the pull is over


def test_the_signal_scratch_fires_only_while_a_move_goes_against_the_leg():
    leg_up = dict(filled={"U": 10.41, "D": 0.0}, paid={"U": 0.48, "D": None})
    assert rules._scratch(_moved(0.0, 0.45, 0.46, **leg_up)) == ("D", 10.41)      # the plain scratch fires
    assert rules._scratch_sig(_moved(0.0, 0.45, 0.46, **leg_up)) is None          # no move: hold the leg
    assert rules._scratch_sig(_moved(-3.0, 0.45, 0.46, **leg_up)) == ("D", 10.41)  # a 3 bp drop against Up
    assert rules._scratch_sig(_moved(3.0, 0.45, 0.46, **leg_up)) is None          # the move favours the leg
    assert rules._scratch_sig(_moved(-3.0, 0.46, 0.47, **leg_up)) is None         # only 2c under water
    assert rules._scratch_sig(_view(0.45, 0.46, **leg_up)) is None                # no Binance data
    leg_down = dict(filled={"U": 0.0, "D": 10.0}, paid={"U": None, "D": 0.43})     # Down bid 0.39, paid 0.43
    assert rules._scratch_sig(_moved(3.0, 0.60, 0.61, **leg_down)) == ("U", 10.0)
    assert rules._scratch_sig(_moved(-3.0, 0.60, 0.61, **leg_down)) is None
    for name, quote in (("spot10sig", rules._spot10), ("deepsig", rules._deepmaker)):
        _, _, rule, _ = rules.resolve(name)
        assert rule.scratch is rules._scratch_sig and rule.quote is quote


def test_deepsig_window_holds_a_losing_leg_until_a_move_goes_against_it():
    strat, books, executor, booked, taken, start, end = _setup("btc_lab_deepsig_15m", minutes=15)
    _spot(strat.signals, "btc", [(t, 60000.0 * (1 - 0.0003 if t >= start + 103 else 1.0))
                                 for t in range(start + 80, start + 120)])

    async def run():
        books.apply(_book("UP", 0.50, 0.51))
        await _turn(strat, start + 100)
        window = strat._windows[("s1", "c")]
        assert {t: p.price for t, p in window.resting.items()} == {"U": 0.48, "D": 0.47}
        executor.record_market_trade({"asset_id": "UP", "side": "SELL", "price": 0.47, "size": 50})
        await _turn(strat, start + 101)
        assert window.filled("U") == 10.41 and set(window.resting) == {"D"}
        books.apply(_book("UP", 0.45, 0.46))                          # 3c under the 0.48 paid, no move: hold
        await _turn(strat, start + 102)
        assert set(window.resting) == {"D"} and taken == []
        await _turn(strat, start + 103.5)                             # a 3 bp drop in 10 s: buy Down at its ask
        assert window.resting == {} and window.state["scratched"]
        books.apply(_book("UP", 0.50, 0.51))
        await _turn(strat, start + 104)                               # no quotes after the scratch
        assert window.resting == {}
        await _turn(strat, end - 75)
        return window

    window = asyncio.run(run())
    assert [(oid, round(price, 2)) for oid, price, _ in taken] == [("d1", 0.55)]
    assert window.done and [oid for oid, _ in booked] == ["u1"]


def test_batch3_time_bands_and_inputs():
    M = {name: rules.resolve(name)[2] for name in ("spot10fav", "microfav", "spot10sig", "deepsig")}
    assert (M["spot10fav"].begin(0, 300), M["spot10fav"].stop(0, 300)) == (0, 297)
    assert (M["microfav"].begin(0, 300), M["microfav"].stop(0, 300), M["microfav"].inputs) == (15, 225, frozenset({"sizes"}))
    assert (M["spot10sig"].begin(0, 300), M["spot10sig"].stop(0, 300)) == (0, 297)
    assert (M["deepsig"].begin(0, 900), M["deepsig"].stop(0, 900)) == (15, 825)
    for name in ("spot10fav", "microfav", "reversebid", "spot10sig", "deepsig"):
        assert rules.rule_name(f"btc_lab_{name}_5m", "_lab_") == name
