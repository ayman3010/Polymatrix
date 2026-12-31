"""cheapfv (lab/cheap_bid.py): the frozen rule of backtesting/research/trader-9eb4/README.md, section "Paper test"."""
from _workers.services.strategies.lab import cheap_bid as C
from _workers.services.strategies.lab import rules
from _workers.services.strategies.lab.tests.test_lab_alt15mk import Sig


def view(up=0.05, up_bid=0.03, up_ask=0.04, filled=None, params=None, coin="btc", length=300, fresh=True):
    return rules.View(signals=Sig(up=up, fresh=fresh), coin=coin, start=0, end=length, now=200.0, up_bid=up_bid,
                      up_ask=up_ask, filled=filled or {"U": 0.0, "D": 0.0}, params=params or {})


def test_registered():
    base, taker, maker, _ = rules.resolve("cheapfv")
    assert base == "cheapfv" and maker is not None and maker.begin(0, 300) == 120.0 and maker.stop(0, 300) == 270.0
    assert rules.rule_name("btc_lab_cheapfv_5m", "_lab_") == "cheapfv"


def test_bids_only_when_fair_covers_ratio_times_price():
    assert C.quote(view(up=0.05)) == {"U": (0.01, 500.0), "D": (0.01, 500.0)}      # U 5% >= 2%, D 95% >= 2%
    assert C.quote(view(up=0.015)) == {"D": (0.01, 500.0)}                          # U 1.5% < 2%
    assert C.quote(view(up=0.05, params={"price_cents": 2})) == {"U": (0.02, 250.0), "D": (0.02, 250.0)}
    assert C.quote(view(up=0.05, params={"price_cents": 4})) == {"D": (0.04, 125.0)}   # U 5% < 8%
    assert C.quote(view(up=0.05, params={"price_cents": 2, "ratio": 3})) == {"D": (0.02, 250.0)}


def test_never_crosses_the_ask():
    assert C.quote(view(up=0.5, up_bid=0.005, up_ask=0.01)) == {"D": (0.01, 500.0)}   # U ask 0.01: no bid at 0.01


def test_one_ticket_per_token_and_window():
    assert C.quote(view(filled={"U": 500.0, "D": 0.0})) == {"D": (0.01, 500.0)}
    assert C.quote(view(filled={"U": 120.0, "D": 497.0})) == {"U": (0.01, 380.0)}     # D: under 5 shares left


def test_stale_feed_and_other_series_quote_nothing():
    assert C.quote(view(fresh=False)) == {}
    assert C.quote(view(coin="eth")) == {}
    assert C.quote(view(length=900)) == {}
