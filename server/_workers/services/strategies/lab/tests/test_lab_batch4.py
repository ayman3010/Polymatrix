"""Batch 4 of the lab (Oct 16): spot10 and trailbid without the cheap bids (strategy-lab/ranking_2026-10-16.md)."""
from _workers.services.strategies.lab import rules
from _workers.services.strategies.lab.tests.test_lab_batch3 import _moved, _view


FLOOR = {"min_bid_cents": 10}                        # the old spot10floor
BAND30 = {"band_low_cents": 30, "band_high_cents": 45}  # the old trailbid30


def test_spot10floor_drops_bids_under_10c():
    assert rules._spot10(_moved(3.0, 0.09, 0.10)) == {"U": (0.09, rules.clip_shares(5.0, 0.09))}
    assert rules._spot10(_moved(3.0, 0.09, 0.10, params=FLOOR)) == {}                       # 9c: the base bids, the twin not
    assert rules._spot10(_moved(3.0, 0.10, 0.11, params=FLOOR)) == rules._spot10(_moved(3.0, 0.10, 0.11))
    assert rules._spot10(_moved(3.0, 0.55, 0.56, params=FLOOR)) == {"U": (0.55, rules.clip_shares(5.0, 0.55))}
    assert rules._spot10(_moved(-3.0, 0.92, 0.93, params=FLOOR)) == {}                      # Down bid 0.07
    assert rules._spot10(_moved(2.0, 0.55, 0.56, params=FLOOR)) == {}                       # no move above the 90th percentile


def test_trailbid30_bids_only_at_30_to_45c():
    assert rules._trailbid(_view(0.25, 0.26)) != {}                                 # the base bids at 25c
    assert rules._trailbid(_view(0.25, 0.26, params=BAND30)) == {}                               # Down is bid 74c: no side in band
    assert rules._trailbid(_view(0.35, 0.36, params=BAND30)) == rules._trailbid(_view(0.35, 0.36))
    assert set(rules._trailbid(_view(0.35, 0.36, params=BAND30))) == {"U"}
    assert set(rules._trailbid(_view(0.60, 0.61, params=BAND30))) == {"D"}                       # Down bid 0.39
    assert rules._trailbid(_view(0.50, 0.51, params=BAND30)) == {}                               # 50c and 49c: out of band


def test_batch4_time_bands_and_names():
    M = {name: rules.resolve(name)[2] for name in ("spot10", "spot10floor", "trailbid", "trailbid30")}
    assert (M["spot10floor"].begin(0, 300), M["spot10floor"].stop(0, 300)) == (M["spot10"].begin(0, 300), M["spot10"].stop(0, 300))
    assert (M["trailbid30"].begin(0, 900), M["trailbid30"].stop(0, 900)) == (M["trailbid"].begin(0, 900), M["trailbid"].stop(0, 900))
    assert rules.rule_name("btc_lab_spot10floor_5m", "_lab_") == "spot10floor"
    assert rules.rule_name("btc_lab_trailbid30_15m", "_lab_") == "trailbid30"
