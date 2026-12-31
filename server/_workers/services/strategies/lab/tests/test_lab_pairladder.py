"""Pair ladder (strategy-lab/mechanism_fair_pair_ladder.md): bids on both sides under fair - 1.5c, several clips
per side, a cap on the unpaired shares and a pull on a 10 s Binance move of 5 bp or more."""
from _workers.services.strategies.lab import rules
from _workers.services.strategies.lab.tests.test_lab_protmaker import _signals, _view


def test_both_sides_at_the_best_bid_capped_at_fair_minus_edge():
    sig = _signals(fair_up=0.60)
    assert rules._pairladder(_view(sig, 0.55, 0.56)) == {"U": (0.55, 5.0), "D": (0.38, 5.0)}    # floor(0.385)
    assert sig.fair_calls[-1] == (True, rules.PROT_VOL_SCALE)
    sig.fair = 0.565
    assert rules._pairladder(_view(sig, 0.55, 0.56)) == {"U": (0.55, 5.0), "D": (0.42, 5.0)}    # floor(0.55), floor(0.42)
    sig.fair = 0.555
    assert rules._pairladder(_view(sig, 0.55, 0.56)) == {"U": (0.54, 5.0), "D": (0.43, 5.0)}
    sig.fair = None
    assert rules._pairladder(_view(sig, 0.55, 0.56)) == {}


def test_band_settings_and_more_than_one_clip_per_side():
    sig = _signals(fair_up=0.85)
    assert set(rules._pairladder(_view(sig, 0.82, 0.83))) == {"U"}              # Down at 0.13 is under 20c
    assert set(rules._pairladder(_view(sig, 0.82, 0.83, params={"min_bid_cents": 10}))) == {"U", "D"}
    sig.fair = 0.50
    view = _view(sig, 0.47, 0.48, filled={"U": 15.0, "D": 10.0})
    assert set(rules._pairladder(view)) == {"U", "D"}                           # 3 clips: Up may fill again
    view = _view(sig, 0.47, 0.48, filled={"U": 20.0, "D": 15.0})
    assert set(rules._pairladder(view)) == {"D"}                                # 4 clips: Up is full
    view = _view(sig, 0.47, 0.48, filled={"U": 10.0, "D": 0.0})
    assert set(rules._pairladder(view)) == {"D"}                                # 10 unpaired Up shares
    assert rules._pairladder(_view(sig, 0.47, 0.48, params={"edge_cents": 4}))["U"] == (0.46, 5.0)


def test_pull_only_on_a_large_move_against_the_side():
    sig = _signals(fair_up=0.50, move=-4.5)
    assert set(rules._pairladder(_view(sig, 0.47, 0.48))) == {"U", "D"}         # 4.5 bp: keep both bids
    sig.move = -5.0
    assert set(rules._pairladder(_view(sig, 0.47, 0.48))) == {"D"}
    sig.move = 6.0
    assert set(rules._pairladder(_view(sig, 0.47, 0.48))) == {"U"}
    assert set(rules._pairladder(_view(sig, 0.47, 0.48, params={"pull_bp": 8}))) == {"U", "D"}


def test_a_bid_keeps_its_queue_place_within_1c_under_the_cap():
    sig, state = _signals(fair_up=0.60), {}
    assert rules._pairladder(_view(sig, 0.55, 0.56, state=state))["U"] == (0.55, 5.0)
    assert rules._pairladder(_view(sig, 0.56, 0.57, state=state))["U"] == (0.55, 5.0)   # best bid up 1c: keep
    assert rules._pairladder(_view(sig, 0.57, 0.58, state=state))["U"] == (0.57, 5.0)   # 2c: follow
    sig.fair = 0.58
    assert rules._pairladder(_view(sig, 0.57, 0.58, state=state))["U"] == (0.56, 5.0)   # over the cap: move down


def test_the_rule_is_registered():
    base, taker, maker, settings = rules.resolve("pairladder", {"edge_cents": 2})
    assert base == "pairladder" and taker is None and maker.quote is rules._pairladder
    assert maker.begin(0, 300) == 5 and maker.stop(0, 300) == 270 and not maker.on_spot
    assert settings == {"edge_cents": 2}
