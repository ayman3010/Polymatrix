"""Scorecard: ET day attribution, open marks, wallet gaps and flags, pause reasons."""
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

from _services import scorecard_service as sc

ET = ZoneInfo("America/New_York")


def ts(y, m, d, h, mi=0):
    return datetime(y, m, d, h, mi, tzinfo=ET).timestamp()


NOW = ts(2026, 11, 15, 15)
BOTS = [dict(key="a1", kind="app", name="Thin maker DOGE", active=True),
        dict(key="a2", kind="app", name="Old bot", active=False),
        dict(key="esports-maker", kind="probe", name="Esports maker", unit_state="active", stopped=None)]


def fill(key, t_fill, cost, shares, pnl=None, t_settle=None, cid="c1", token="t1", rebate=None, outcome="Up"):
    return dict(key=key, t_fill=t_fill, cost=cost, shares=shares, pnl=pnl, t_settle=t_settle, cid=cid, token=token,
                rebate=rebate, outcome=outcome)


def test_days_marks_and_wallet_gap():
    fills = [
        # 23:30 ET on Nov 14 is Nov 14 (04:30 UTC on Nov 15); it settles after midnight ET, on Nov 15
        fill("a1", ts(2026, 11, 14, 23, 30), 2.5, 5, pnl=2.5, t_settle=ts(2026, 11, 15, 0, 10), cid="c1", rebate=0.01),
        fill("a1", ts(2026, 11, 15, 10), 3.0, 5, pnl=None, cid="c2", token="t2"),
        fill("esports-maker", ts(2026, 11, 15, 9), 2.0, 5, pnl=-2.0, t_settle=ts(2026, 11, 15, 12), cid="c3",
             token="t3", rebate=0.02),
    ]
    positions = [dict(conditionId="c1", asset="t1", status="CLOSED", size=0, realizedPnl=2.5, unrealizedPnl=0),
                 dict(conditionId="c2", asset="t2", status="OPEN", size=5, curPrice=0.8, realizedPnl=0,
                      unrealizedPnl=1.0, outcome="Up"),
                 dict(conditionId="c3", asset="t3", status="CLOSED", size=0, realizedPnl=-2.0, unrealizedPnl=0)]
    activity = [dict(type="TRADE", side="BUY", conditionId="c1", usdcSize=2.5, timestamp=ts(2026, 11, 14, 23, 30)),
                dict(type="TRADE", side="BUY", conditionId="c2", usdcSize=3.9, timestamp=ts(2026, 11, 15, 10)),
                dict(type="TRADE", side="BUY", conditionId="c3", usdcSize=2.0, timestamp=ts(2026, 11, 15, 9)),
                dict(type="TRADE", side="BUY", conditionId="zz", usdcSize=7.0, timestamp=ts(2026, 11, 15, 11)),
                dict(type="MAKER_REBATE", usdcSize=1.25, timestamp=ts(2026, 11, 15, 8))]
    evidence = {"a1": dict(mean=-0.03, se=0.04, n=94, horizon="60 s + rebate", fills_today=48, day_cap=30)}
    rows = sc.build(NOW, BOTS, fills, positions, activity, evidence, [])
    d14, d15 = date(2026, 11, 14), date(2026, 11, 15)

    a14, a15 = rows[("a1", d14)], rows[("a1", d15)]
    assert (a14["fills"], a14["staked"], a14["settled_pnl"], a14["rebate"]) == (1, 2.5, 0.0, 0.01)
    assert (a15["fills"], a15["staked"], a15["settled_pnl"]) == (1, 3.0, 2.5)
    assert a15["open_cost"] == 3.0 and a15["open_value"] == pytest.approx(4.0)
    assert a15["markout_n"] == 94 and a15["day_cap"] == 30 and a15["paused"] is False
    # wallet: 3.90 bought vs 3.00 staked on Nov 15 -> flagged; the settled market c1 agrees (2.50 = 2.50)
    assert a15["gap_staked"] == pytest.approx(0.9) and a15["gap_pnl"] == pytest.approx(0.0)
    assert a15["flag"] == "staked gap +0.90"
    assert a14["flag"] is None

    p15 = rows[("esports-maker", d15)]
    assert p15["settled_pnl"] == -2.0 and p15["wallet_pnl"] == -2.0 and p15["flag"] is None
    assert rows[("_other", d15)]["wallet_staked"] == 7.0
    assert rows[("_wallet", d15)]["rebate"] == 1.25
    assert ("a2", d15) not in rows                       # a stopped bot with nothing in the view has no row


def test_shared_market_and_pause_reasons():
    bots = BOTS + [dict(key="a3", kind="app", name="Other", active=True)]
    fills = [fill("a1", ts(2026, 11, 15, 9), 1.0, 2, pnl=1.0, t_settle=ts(2026, 11, 15, 9, 30), cid="cx"),
             fill("a3", ts(2026, 11, 15, 9), 1.0, 2, pnl=-1.0, t_settle=ts(2026, 11, 15, 9, 30), cid="cx")]
    activity = [dict(type="TRADE", side="BUY", conditionId="cx", usdcSize=2.0, timestamp=ts(2026, 11, 15, 9))]
    rows = sc.build(NOW, bots, fills, [], activity, {}, [])
    assert "1 shared markets" in rows[("a1", date(2026, 11, 15))]["flag"]

    events = [dict(k="trail_pause", dry=True, key="a2", p=-9, m=1),
              dict(k="event", action="pause", dry=False, bots=[dict(id="a2")]),
              dict(k="trail_pause", dry=False, key="a2", p=-6.84, m=5.53)]
    assert sc.app_pause_reason("a2", events) == "drawdown stop: P -6.84, M 5.53"
    assert sc.app_pause_reason("a2", events[:2]) == "account guard pause"
    assert sc.pause_state(dict(kind="probe", unit_state="inactive", stopped=None), []) == (True, "unit inactive")
    assert sc.pause_state(dict(kind="probe", unit_state="active", stopped="loss_stop 6.50"), []) == (True, "loss_stop 6.50")


class FakeDb:
    def __init__(self):
        self.rows = {}

    def execute_query(self, sql, params=None, **_):
        cols = ["bot_key", "day"] + sc.COLS
        new = dict(zip(cols, params))
        old = self.rows.get((new["bot_key"], new["day"]))
        if old:                                           # the COALESCE of the update for the box-only fields
            for c in sc.KEEP_OLD:
                if new[c] is None:
                    new[c] = old[c]
        self.rows[(new["bot_key"], new["day"])] = new


def test_upsert_keeps_end_of_day_fields():
    db = FakeDb()
    rows = sc.build(NOW, BOTS, [fill("a1", ts(2026, 11, 15, 10), 3.0, 5, cid="c2", token="t2")],
                    [dict(conditionId="c2", asset="t2", status="OPEN", size=5, curPrice=0.8)], [], {}, [])
    sc.upsert(db, rows)
    assert db.rows[("a1", date(2026, 11, 15))]["open_value"] == pytest.approx(4.0)
    # the next day: Nov 15 is built again without marks; the stored end-of-day mark stays
    later = sc.build(ts(2026, 11, 16, 1), BOTS, [fill("a1", ts(2026, 11, 15, 10), 3.0, 5, pnl=2.0,
                                                      t_settle=ts(2026, 11, 16, 0, 30), cid="c2", token="t2")],
                     None, None, {}, [])
    sc.upsert(db, later)
    assert db.rows[("a1", date(2026, 11, 15))]["open_value"] == pytest.approx(4.0)
    assert db.rows[("a1", date(2026, 11, 16))]["settled_pnl"] == 2.0
