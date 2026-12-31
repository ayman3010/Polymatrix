"""alt15mk (lab/alt15_maker.py): the frozen rule of strategy-lab/mechanism_alt15m_touch_paper.md section 2."""
from _workers.services.strategies.lab import alt15_maker as A
from _workers.services.strategies.lab import rules


class Sig:
    def __init__(self, up=0.6, fresh=True):
        self.up, self.fresh = up, fresh

    def chain_span_s(self, coin, now):
        return 1000.0

    def stream_age_s(self, now):
        return 0.1 if self.fresh else 10.0

    def chain_age_s(self, coin, now):
        return 0.5

    def fair_up(self, coin, s, e, t, binance=False):
        return self.up


def view(up_bid=0.50, up_ask=0.52, filled=None, params=None, sig=None, coin="sol", length=900):
    return rules.View(signals=sig or Sig(), coin=coin, start=0, end=length, now=10.0, up_bid=up_bid, up_ask=up_ask,
                      filled=filled or {"U": 0.0, "D": 0.0}, params=params or {})


def test_registered():
    base, taker, maker, _ = rules.resolve("alt15mk")
    assert maker is not None and maker.begin(0, 900) == 2.0 and maker.stop(0, 900) == 840.0


def test_gate_on_quotes_only_the_covered_side():
    q = A.quote(view(sig=Sig(up=0.53)))          # Up 0.53 - 0.50 = 3c >= 2c; Down 0.47 - 0.48 < 2c
    assert q == {"U": (0.5, 5.0)}


def test_no_gate_quotes_both_sides():
    q = A.quote(view(params={"margin_cents": -1}, sig=Sig(up=0.1)))
    assert q == {"U": (0.5, 5.0), "D": (0.48, 5.0)}


def test_stale_feed_stops_gated_quotes_only():
    assert A.quote(view(sig=Sig(fresh=False))) == {}
    assert A.quote(view(params={"margin_cents": -1}, sig=Sig(fresh=False))) != {}


def test_inventory_cap_and_band_and_series():
    q = A.quote(view(params={"margin_cents": -1}, filled={"U": 15.0, "D": 0.0}))
    assert "U" not in q and "D" in q
    assert A.quote(view(up_bid=0.97, up_ask=0.98, params={"margin_cents": -1})) == {}   # U 97c, D 2c: both out of band
    assert A.quote(view(params={"margin_cents": -1}, coin="btc")) == {}
    assert A.quote(view(params={"margin_cents": -1}, length=300)) == {}


def test_late_rule_stops_3_s_before_the_end():
    base, taker, maker, _ = rules.resolve("alt15late")
    assert base == "alt15late" and maker is not None and maker.begin(0, 900) == 2.0 and maker.stop(0, 900) == 897.0
    assert maker.quote is A.quote


def test_band_hi_setting_keeps_only_cheap_bids():
    q = A.quote(view(params={"margin_cents": -1, "band_hi": 0.5}))      # U 0.50 in, D 0.48 in
    assert set(q) == {"U", "D"}
    q = A.quote(view(up_bid=0.60, up_ask=0.62, params={"margin_cents": -1, "band_hi": 0.5}))  # U 0.60 out, D 0.38 in
    assert set(q) == {"D"}


def test_bnb_and_doge_quote():
    for coin in ("bnb", "doge"):
        assert A.quote(view(params={"margin_cents": -1}, coin=coin)) == {"U": (0.5, 5.0), "D": (0.48, 5.0)}
