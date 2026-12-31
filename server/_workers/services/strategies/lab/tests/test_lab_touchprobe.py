"""touchprobe (Nov 13, strategy-lab/probe_plan_queue_place.md): a plain 5-share bid at the best bid, a probe of our queue place."""
from _workers.services.strategies.lab import rules
from _workers.services.strategies.lab_strategy import LIVE_MAKER_RULES

S, E = 10_000, 10_300


def _view(up_bid=0.48, up_ask=0.50, bid_size=40.0, ask_size=30.0, state=None, filled=None, usdc=1.0):
    return rules.View(signals=None, coin="eth", start=S, end=E, now=S + 60, up_bid=up_bid, up_ask=up_ask, usdc=usdc,
                      state={} if state is None else state, up_bid_size=bid_size, up_ask_size=ask_size,
                      filled={"U": 0.0, "D": 0.0} if filled is None else filled)


def test_bids_five_shares_at_the_best_bid_of_both_tokens():
    assert rules._touchprobe(_view()) == {"U": (0.48, 5.0), "D": (0.5, 5.0)}


def test_only_in_20c_to_80c():
    assert rules._touchprobe(_view(up_bid=0.15, up_ask=0.17)) == {}            # Up 15c, Down 83c
    assert rules._touchprobe(_view(up_bid=0.80, up_ask=0.81)) == {"U": (0.8, 5.0)}   # Down bid 19c is out


def test_no_new_level_and_no_level_of_only_our_shares():
    assert rules._touchprobe(_view(bid_size=0.0, ask_size=0.0)) == {}
    st = {"live_resting": {"U": (0.48, 5.0), "D": (0.5, 5.0)}}                # live: our bids rest at 48c / 50c
    assert rules._touchprobe(_view(bid_size=5.0, ask_size=5.0, state=st)) == {}   # only ours left: pull
    assert rules._touchprobe(_view(bid_size=5.5, ask_size=30.0, state=st)) == {"U": (0.48, 5.0), "D": (0.5, 5.0)}
    # The book does not show our new bid yet: the shares there are other makers'.
    assert rules._touchprobe(_view(bid_size=3.0, ask_size=3.0, state=st)) == {"U": (0.48, 5.0), "D": (0.5, 5.0)}
    # Paper (no live_resting): any shares of other makers keep the bid.
    assert rules._touchprobe(_view(bid_size=3.0, ask_size=3.0, state={})) == {"U": (0.48, 5.0), "D": (0.5, 5.0)}


def test_one_fill_per_token():
    assert rules._touchprobe(_view(filled={"U": 5.0, "D": 0.0})) == {"D": (0.5, 5.0)}
    assert rules._touchprobe(_view(filled={"U": 2.0, "D": 5.0})) == {}


def test_registered_live_with_sizes():
    maker = rules.MAKER_RULES["touchprobe"]
    assert maker.begin(S, E) == S + 20 and maker.stop(S, E) == E - 30
    assert "sizes" in maker.inputs and "touchprobe" in LIVE_MAKER_RULES
    assert rules.resolve("touchprobe")[2] is maker
