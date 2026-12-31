"""server/_core/market_cap.py: the worst-case loss in one market and the cap."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from _core import market_cap as mc  # noqa: E402


def test_cap():
    assert mc.cap_usd(5, 5) == 5 and mc.cap_usd(5, 5, "strict") == 1.25
    assert mc.cap_usd(29.5, 2.5) == 7.375 and mc.cap_usd(0, 5) is None and mc.cap_usd(None, 5) is None


def test_worst_case():
    assert mc.worst_case({}, {}, {}) == 0
    assert mc.worst_case({"D": 2.5}, {"D": 5}, {}) == 2.5                        # the other side wins
    assert mc.worst_case({}, {}, {"U": 2.5, "D": 2.4}) == 2.5                    # two bids: one side can lose
    assert mc.worst_case({"U": 2.5, "D": 2.3}, {"U": 5, "D": 5}, {}) == 0       # a pair at 0.96: no loss
    assert mc.worst_case({"U": 2.6, "D": 2.55}, {"U": 5, "D": 5}, {}) == 0.15   # a pair at 1.03: 0.15 locked
    assert mc.worst_case({"U": 2.5}, {"U": 5}, {"D": 2.4}) == 2.5               # U loses: 2.5; D loses: 2.4 + 2.5 - 5
    assert mc.worst_case({"D": 17.75}, {"D": 36}, {}, outcomes=("U", "D")) == 17.75


def test_refuse_the_old_quote_case():
    cap = mc.cap_usd(5.0, 5.0)
    cost, shares = {}, {}
    took = 0
    for _ in range(5):                                                           # 5 buys of Down at about 0.50
        no, _ = mc.refuse(cost, shares, {}, "D", 2.5, cap, outcomes=("U", "D"))
        if no:
            break
        cost["D"] = cost.get("D", 0) + 2.5
        shares["D"] = shares.get("D", 0) + 5
        took += 1
    assert took == 2 and cost["D"] == 5.0                                        # was 5 buys, 17.75 USD
    no, loss = mc.refuse({}, {}, {}, "D", 2.5, mc.cap_usd(5.0, 5.0, "strict"))
    assert no and loss == 2.5                                                    # strict S/4: no buy at all


def test_day_cap_helpers(monkeypatch):
    assert mc.day_cap_of({"max_fills_day": 3}) == 3 and mc.day_cap_of({}) is None and mc.day_cap_of(None) is None
    assert mc.day_cap_of({"max_fills_day": "x"}) is None
    assert mc.day_capped(3, 3) and not mc.day_capped(2, 3) and not mc.day_capped(99, None)
    assert mc.et_day(1794729600) == "2026-11-15"                      # 08:00 UTC = 03:00 EST
    assert mc.et_day(1794715200) == "2026-11-14"                      # 04:00 UTC = 23:00 EST the day before
    assert str(mc.et_day_start_utc(1794729600)) == "2026-11-15 05:00:00"
    monkeypatch.delenv("DAY_CAP_MODE", raising=False)
    assert not mc.day_enforced()
    monkeypatch.setenv("DAY_CAP_MODE", "live")
    assert mc.day_enforced()
