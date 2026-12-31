"""Engine step 3: the user-WS shadow state and its diff against REST."""
from __future__ import annotations

from engine.user_stream import Gaps, Persist, ShadowState, compare, redact

T0 = 1_763_200_000.0
KEY = "api-key-self"
WALLET = "0xWallet"


def st():
    return ShadowState(WALLET, KEY, clock=lambda: T0 + 1000)


def order_ev(cid, sm, typ="UPDATE", orig=10):
    return {"event_type": "order", "id": cid, "type": typ, "original_size": orig, "size_matched": sm, "price": 0.5,
            "side": "BUY", "asset_id": "tok", "market": "0xc", "owner": KEY}


def trade_ev(tid, status, makers, trader_side="MAKER", taker="0xtaker", t=T0 + 100):
    return {"event_type": "trade", "id": tid, "status": status, "market": "0xc", "asset_id": "tok", "side": "SELL",
            "price": 0.5, "size": 5, "taker_order_id": taker, "trader_side": trader_side, "match_time": str(int(t)),
            "maker_orders": [{"order_id": o, "owner": own, "matched_amount": a, "price": 0.5, "asset_id": "tok"}
                             for o, own, a in makers]}


def live_gaps():
    g = Gaps(T0)
    g.up(T0 + 1)
    return g


def test_order_state_is_cumulative_and_cancel_closes():
    s = st()
    for sm in (2, 2, 1, 4):
        s.on_order(order_ev("0xA", sm), T0 + 10)
    o = s.orders["0xa"]
    assert o.size_matched == 4 and o.open
    s.on_order(order_ev("0xA", 4, typ="CANCELLATION"), T0 + 20)
    assert not o.open


def test_only_our_legs_are_fills():
    s = st()
    s.on_trade(trade_ev("t1", "MATCHED", [("0xmine", KEY, 5), ("0xtheirs", "other-key", 3)]), T0)
    s.on_trade(trade_ev("t1", "CONFIRMED", [("0xmine", KEY, 5), ("0xtheirs", "other-key", 3)]), T0 + 5)
    assert list(s.book.fills) == [("t1", "0xmine")] and s.book.fills[("t1", "0xmine")].final
    s.on_trade(trade_ev("t2", "MATCHED", [("0xx", "other-key", 5)], trader_side="TAKER", taker="0xMyTaker"), T0)
    assert ("t2", "0xmytaker") in s.book.fills


def test_clean_state_has_no_diff():
    s = st()
    now = T0 + 1000
    s.on_order(order_ev("0xA", 0), T0 + 100)
    s.on_trade(trade_ev("t1", "CONFIRMED", [("0xB", KEY, 5)]), T0 + 100)
    rest_open = [{"id": "0xA", "size_matched": "0", "created_at": T0 + 100, "status": "LIVE"}]
    rest_trades = [trade_ev("t1", "CONFIRMED", [("0xB", KEY, 5)])]
    assert compare(s, live_gaps(), rest_open, rest_trades, {}, now, T0) == []


def test_diffs_and_their_explanations():
    s = st()
    g = live_gaps()
    g.down(T0 + 500)
    g.up(T0 + 520)
    now = T0 + 1000
    s.on_order(order_ev("0xOPEN", 0), T0 + 100)                # REST says it is done; the socket missed it
    s.on_order(order_ev("0xSM", 1), T0 + 100)                  # size_matched differs
    rest_open = [{"id": "0xSM", "size_matched": "3", "created_at": T0 + 100},
                 {"id": "0xNEW1", "size_matched": "0", "created_at": T0 + 300},    # unexplained
                 {"id": "0xNEW2", "size_matched": "0", "created_at": T0 + 510},    # in the gap
                 {"id": "0xOLD", "size_matched": "0", "created_at": T0 - 50},      # before the start
                 {"id": "0xYOUNG", "size_matched": "0", "created_at": now - 3}]    # too young: no diff
    rest_orders = {"0xopen": {"status": "MATCHED", "size_matched": "10"}}
    rest_trades = [trade_ev("t9", "CONFIRMED", [("0xC", KEY, 5)], t=T0 + 300)]
    d = {x["key"]: x for x in compare(s, g, rest_open, rest_trades, rest_orders, now, T0)}
    assert d["0xnew1"]["kind"] == "open_order_missing_in_ws" and d["0xnew1"]["explained"] is None
    assert d["0xnew2"]["explained"] == "ws_gap"
    assert d["0xold"]["explained"] == "before_start"
    assert "0xyoung" not in d
    assert d["0xsm"]["kind"] == "size_matched_differs"
    assert d["0xopen"]["kind"] == "ws_open_rest_done"
    assert d["t9:0xc"]["kind"] == "fill_missing_in_ws"


def test_failed_differs():
    s = st()
    s.on_trade(trade_ev("t1", "MATCHED", [("0xB", KEY, 5)]), T0 + 100)
    d = compare(s, live_gaps(), [], [trade_ev("t1", "FAILED", [("0xB", KEY, 5)])], {}, T0 + 1000, T0)
    assert [x["kind"] for x in d] == ["fill_failed_differs"]


def test_expired_gtd():
    s = st()
    s.on_order(order_ev("0xG", 0), T0 + 100)
    d = compare(s, live_gaps(), [], [], {"0xg": {"status": "CANCELED", "expiration": str(int(T0 + 400))}},
                T0 + 1000, T0)
    assert d[0]["kind"] == "ws_open_rest_expired"


def test_persist_needs_two_polls():
    p = Persist()
    a = dict(kind="k", key="1", explained=None)
    b = dict(kind="k", key="2", explained=None)
    assert p.step([a, b]) == []
    assert p.step([a]) == [a]          # a is in 2 polls; b went away (transient)
    assert p.step([a]) == []           # written once
    assert p.transient == 1


def test_redact_owner():
    ev = trade_ev("t", "MATCHED", [("0x1", KEY, 5), ("0x2", "someone", 1)])
    ev["owner"] = KEY
    r = redact(ev, KEY)
    assert r["owner"] == "self" and [m["owner"] for m in r["maker_orders"]] == ["self", "other"]
    assert KEY not in str(r)
