"""Engine step 2 tests (docs/engine_plan.md section 7, task 3, and the step 2 row of section 4)."""
from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from engine import bus as busmod
from engine import fills as fl
from engine.ledger import Ledger, MemorySink, Wal
from engine.orders import LiveDisabled, LiveVenue, OrderManager, PaperVenue, State
from engine.risk import BotRisk, Intent, RiskGate
from engine.spec import ImmutableSpec, SpecError, SpecStore, from_dict, load_spec

SPEC_FILE = Path(__file__).resolve().parents[1] / "specs" / "btc-move-maker.yaml"
COND, TOKEN = "0xcond", "tok-up"


class Clock:
    def __init__(self, t: float = 1_763_200_000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t


def make(tmp_path, clock=None, venue=None, sink=None, **risk):
    clock = clock or Clock()
    sink = sink or MemorySink()
    ledger = Ledger(tmp_path / "wal.jsonl", sink, clock=clock)
    gate = RiskGate(ledger.lag_s, clock=clock)
    gate.bots["b1"] = BotRisk(bot_id="b1", **{"stop_usd": 20.0, "stage_shares": 10, **risk})
    gate.mark_registry_read()
    m = OrderManager(venue or PaperVenue(), gate, ledger, clock=clock)
    return m, gate, ledger, sink, clock


def intent(size=5, price=0.5, side="BUY", cond=COND, outcome="Up", token=TOKEN):
    return Intent(bot_id="b1", condition_id=cond, token_id=token, outcome=outcome, side=side, price=price, size=size)


def trade(trade_id, status, makers, taker_id="0xother", size=5, price=0.5, side="SELL", **kw):
    return {"event_type": "trade", "id": trade_id, "status": status, "market": COND, "asset_id": TOKEN, "side": side,
            "price": price, "size": size, "taker_order_id": taker_id,
            "maker_orders": [{"order_id": oid, "asset_id": TOKEN, "matched_amount": amt, "price": price,
                              "outcome": "Up"} for oid, amt in makers], **kw}


def run(coro):
    return asyncio.run(coro)


# ---- spec ------------------------------------------------------------------------------------------------------------
def test_btc_move_maker_spec_validates():
    spec = load_spec(SPEC_FILE.read_text())
    assert spec.id == "btc-move-maker" and spec.rule == "signalbid@v6" and spec.live
    assert len(spec.version) == 12 and spec.risk["stop_usd"] == 22.5
    assert load_spec(SPEC_FILE.read_text()).version == spec.version      # stable version


def test_spec_errors_are_listed():
    raw = load_spec(SPEC_FILE.read_text()).raw
    bad = {**raw, "risk": {**raw["risk"], "stop_usd": 0}, "engine": {**raw["engine"], "live_allowed": False},
           "typo_key": 1}
    with pytest.raises(SpecError) as e:
        from_dict(bad)
    msg = str(e.value)
    assert "stop_usd" in msg and "live_allowed" in msg and "typo_key" in msg


def test_live_spec_is_immutable():
    store = SpecStore()
    spec = load_spec(SPEC_FILE.read_text())
    s1 = store.put(spec)
    assert store.put(spec) is s1                                           # same version: no change
    changed = from_dict({**spec.raw, "params": {**spec.raw["params"], "move_bp": 3.0}})
    with pytest.raises(ImmutableSpec):
        store.put(changed)
    with pytest.raises(ImmutableSpec):
        store.put(changed, owner=True, paused=False)                       # the owner must pause first
    s2 = store.put(changed, owner=True, paused=True)
    assert s2.stage_id != s1.stage_id and s2.stage_id.startswith("btc-move-maker:2:")


def test_paper_spec_changes_freely():
    raw = load_spec(SPEC_FILE.read_text()).raw
    paper = from_dict({**raw, "id": "btc-move-paper", "modes": {"live": False, "paper_twin": False}})
    store = SpecStore()
    store.put(paper)
    store.put(from_dict({**paper.raw, "params": {**paper.raw["params"], "move_bp": 3.0}}))
    assert len(store.stages["btc-move-paper"]) == 2


# ---- bus -------------------------------------------------------------------------------------------------------------
def test_bus_isolates_handler_errors():
    b = busmod.Bus()
    seen = []
    b.subscribe("book", lambda e: 1 / 0)
    b.subscribe("book", lambda e: seen.append(e.data["x"]))
    b.subscribe(busmod.ANY, lambda e: seen.append("any"))
    assert b.publish(busmod.Event("book", {"x": 1})) == 3
    assert seen == [1, "any"] and b.errors == 1


# ---- fill identity ---------------------------------------------------------------------------------------------------
def placed(tmp_path, n=1, **kw):
    m, gate, ledger, sink, clock = make(tmp_path, **kw)
    orders = [run(m.place(intent())) for _ in range(n)]
    for o in orders:
        assert o.state == State.OPEN
    return m, gate, ledger, sink, clock, orders


def test_matched_mined_confirmed_gives_one_fill(tmp_path):
    m, gate, ledger, sink, clock, (o,) = placed(tmp_path)
    for st in ("MATCHED", "MATCHED", "MINED", "CONFIRMED", "CONFIRMED"):
        m.on_trade_event(trade("t1", st, [(o.clob_id, 5)]))
    assert len(m.book.fills) == 1
    f = m.book.fills[("t1", o.clob_id)]
    assert f.status == "CONFIRMED" and f.final and f.booked == 5
    assert gate.bots["b1"].shares[COND]["Up"] == pytest.approx(5)          # booked once
    ledger.flush()
    assert len(sink.tables["fill"]) == 1


def test_failed_reverses_the_fill(tmp_path):
    m, gate, ledger, sink, clock, (o,) = placed(tmp_path)
    m.on_trade_event(trade("t1", "MATCHED", [(o.clob_id, 5)]))
    assert gate.bots["b1"].cost[COND]["Up"] == pytest.approx(2.5)
    m.on_trade_event(trade("t1", "FAILED", [(o.clob_id, 5)]))
    f = m.book.fills[("t1", o.clob_id)]
    assert f.reversed and f.final and f.booked == 0
    assert gate.bots["b1"].cost[COND]["Up"] == pytest.approx(0)
    assert gate.bots["b1"].shares[COND]["Up"] == pytest.approx(0)
    m.on_trade_event(trade("t1", "MATCHED", [(o.clob_id, 5)]))              # a late repeat books nothing
    assert gate.bots["b1"].shares[COND]["Up"] == pytest.approx(0) and f.anomalies == 1
    ledger.flush()
    (row,) = sink.tables["fill"].values()
    assert row["reversed"] is True and row["status"] == "FAILED"


def test_confirmed_then_failed_changes_nothing(tmp_path):
    m, gate, *_ , (o,) = placed(tmp_path)
    m.on_trade_event(trade("t1", "CONFIRMED", [(o.clob_id, 5)]))
    m.on_trade_event(trade("t1", "FAILED", [(o.clob_id, 5)]))
    assert m.book.fills[("t1", o.clob_id)].booked == 5


def test_one_taker_trade_on_two_of_our_orders_gives_two_fills(tmp_path):
    m, gate, ledger, sink, clock, (a, b) = placed(tmp_path, n=2, stop_usd=100.0)
    for st in ("MATCHED", "CONFIRMED"):
        m.on_trade_event(trade("t9", st, [(a.clob_id, 5), ("0xsomeoneelse", 3), (b.clob_id, 2)], size=10))
    assert set(m.book.fills) == {("t9", a.clob_id), ("t9", b.clob_id)}
    assert m.book.booked_by_order(a.clob_id) == 5 and m.book.booked_by_order(b.clob_id) == 2
    assert gate.bots["b1"].shares[COND]["Up"] == pytest.approx(7)
    ledger.flush()
    assert len(sink.tables["fill"]) == 2


def test_order_size_comes_from_cumulative_size_matched(tmp_path):
    m, gate, ledger, sink, clock, (o,) = placed(tmp_path)
    for sm in (2, 2, 1, 4):                                               # repeats and a late older event
        m.on_order_event({"event_type": "order", "id": o.clob_id, "type": "UPDATE", "size_matched": sm})
    assert o.size_matched == 4 and o.state == State.PARTIAL
    m.on_order_event({"event_type": "order", "id": o.clob_id, "type": "UPDATE", "size_matched": 5})
    assert o.state == State.FILLED
    assert "b1" in gate.bots and o.order_key not in gate.bots["b1"].open_orders


def test_ws_event_before_the_ack_waits(tmp_path):
    class SlowVenue(PaperVenue):
        async def post(self, order):
            m.on_trade_event(trade("t0", "MATCHED", [("0xabc", 5)]))       # the WS is faster than the HTTP return
            m.on_order_event({"event_type": "order", "id": "0xABC", "size_matched": 5})
            return {"clob_id": "0xAbC", "status": "live"}
    m, gate, *_ = make(tmp_path, venue=SlowVenue())
    o = run(m.place(intent()))
    assert o.state == State.FILLED and m.book.booked_by_order("0xabc") == 5


def test_trade_legs_maker_side_and_mint():
    ev = trade("t1", "MATCHED", [("0xm1", 5)], side="BUY")
    ev["maker_orders"].append({"order_id": "0xm2", "asset_id": "tok-down", "matched_amount": 5, "price": 0.5})
    legs = fl.legs(ev, lambda oid, owner: oid in ("0xm1", "0xm2"))
    assert [(l.clob_order_id, l.side) for l in legs] == [("0xm1", "SELL"), ("0xm2", "BUY")]


# ---- WAL -------------------------------------------------------------------------------------------------------------
KILL_SCRIPT = textwrap.dedent("""
    import asyncio, os, sys
    sys.path.insert(0, sys.argv[2])
    from engine.ledger import Ledger
    class Down:
        def write(self, recs): raise ConnectionError("db down")
    led = Ledger(sys.argv[1], Down())
    for i in range(20):
        led.record("fill", f"t{i}:0xo", {"trade_id": f"t{i}", "clob_order_id": "0xo", "size": i})
        if i == 9:
            led.sink = __import__("engine.ledger", fromlist=["MemorySink"]).MemorySink()
            led.flush()                                   # the first 10 reach the sink, the ack is written
            led.sink = Down()
    with open(sys.argv[1], "ab") as fh:                   # a torn write, then a hard kill
        fh.write(b'{"kind":"fill","key":"t99')
        fh.flush()
    os._exit(9)
""")


def test_wal_replay_after_a_kill_no_loss_no_duplicate(tmp_path):
    wal = tmp_path / "wal.jsonl"
    server = str(Path(__file__).resolve().parents[2])
    p = subprocess.run([sys.executable, "-c", KILL_SCRIPT, str(wal), server], capture_output=True, text=True)
    assert p.returncode == 9, p.stderr
    sink = MemorySink()
    for i in range(10):                                   # what the sink got before the kill
        sink.tables["fill"][(f"t{i}", "0xo")] = {"trade_id": f"t{i}", "clob_order_id": "0xo", "size": i, "wal_seq": 0}
    led = Ledger(wal, sink)
    recs = led.recover()
    assert len(recs) == 20                                # the torn line is not a record
    assert len(led.pending) == 10                         # only the records after the ack
    led.flush()
    assert len(sink.tables["fill"]) == 20                 # no loss
    assert sorted(r["size"] for r in sink.tables["fill"].values()) == list(range(20))
    led.recover()                                         # a second replay of everything
    replay = Ledger(wal, sink)
    replay.pending = list(Wal.read(wal))
    replay.flush()
    assert len(sink.tables["fill"]) == 20                 # no duplicate
    rec = led.record("fill", "tnew:0xo", {"trade_id": "tnew", "clob_order_id": "0xo", "size": 1})
    assert rec["seq"] > recs[-1]["seq"]                   # the WAL continues after the torn tail
    assert len(Wal.read(wal)) == 21


def test_manager_rebuilds_from_the_wal(tmp_path):
    m, gate, ledger, sink, clock, (o,) = placed(tmp_path)
    m.on_trade_event(trade("t1", "MATCHED", [(o.clob_id, 3)]))
    m.on_order_event({"event_type": "order", "id": o.clob_id, "size_matched": 3})
    m2, gate2, ledger2, *_ = make(tmp_path / "x")
    m2.rebuild(Wal.read(tmp_path / "wal.jsonl"))
    o2 = m2.orders[o.order_key]
    assert o2.state == State.PARTIAL and o2.size_matched == 3
    assert gate2.bots["b1"].shares[COND]["Up"] == pytest.approx(3)
    assert gate2.bots["b1"].open_orders[o.order_key][2] == pytest.approx(1.0)   # 2 shares x 0.5 still open
    m2.on_trade_event(trade("t1", "CONFIRMED", [(o.clob_id, 3)]))               # no second booking after a restart
    assert gate2.bots["b1"].shares[COND]["Up"] == pytest.approx(3)


def test_wal_is_written_before_the_post(tmp_path):
    seen = {}

    class Spy(PaperVenue):
        async def post(self, order):
            seen["wal"] = [r["row"]["state"] for r in Wal.read(tmp_path / "wal.jsonl")]
            return await super().post(order)
    m, *_ = make(tmp_path, venue=Spy())
    run(m.place(intent()))
    assert seen["wal"] == ["sending"]


def test_ledger_error_means_no_post(tmp_path):
    posts = []

    class Spy(PaperVenue):
        async def post(self, order):
            posts.append(order)
            return await super().post(order)
    m, gate, ledger, *_ = make(tmp_path, venue=Spy())
    ledger.wal._fh.close()                                # the WAL cannot be written
    o = run(m.place(intent()))
    assert o.state == State.REJECTED and o.reason.startswith("ledger:") and posts == []
    assert gate.bots["b1"].open_orders == {}


# ---- risk gate -------------------------------------------------------------------------------------------------------
def test_ledger_lag_above_5_s_refuses(tmp_path):
    sink = MemorySink()
    m, gate, ledger, sink, clock = make(tmp_path, sink=sink, stop_usd=100.0)
    sink.fail = True
    assert run(m.place(intent())).state == State.OPEN    # the record waits in the queue
    ledger.flush()
    clock.t += 4.9
    gate.mark_registry_read()
    assert gate.check(intent()).ok
    clock.t += 0.2
    gate.mark_registry_read()
    d = gate.check(intent())
    assert not d.ok and d.reason == "ledger_lag"
    sink.fail = False
    ledger.flush()
    assert gate.check(intent()).ok


def test_gate_fails_closed(tmp_path):
    m, gate, ledger, sink, clock = make(tmp_path)
    assert gate.check(Intent("nobot", COND, TOKEN, "Up", "BUY", 0.5, 1)).reason == "unknown_bot"
    clock.t += 16
    assert gate.check(intent()).reason == "registry_stale"
    gate.mark_registry_read()
    gate.ledger_lag = lambda: 1 / 0
    assert gate.check(intent()).reason == "gate_error"


def test_gate_checks(tmp_path):
    m, gate, ledger, sink, clock = make(tmp_path, stop_usd=10.0, max_fills_day=2, opening_pnl=-1.0)
    b = gate.bots["b1"]
    assert gate.check(intent(size=11)).reason == "stage_size"
    b.pause.add("account_guard")
    assert gate.check(intent()).reason == "paused"
    b.pause.discard("account_guard")
    # market cap: C = max(10/4, 2.5) = 2.5; one 2.5 USD order fits, a second in the same market does not
    o1 = run(m.place(intent()))
    assert o1.state == State.OPEN
    assert gate.check(intent()).reason == "market_cap"
    # day cap counts filled + open: 1 open + 1 filled in another market = 2 = cap
    o2 = run(m.place(intent(cond="0xc2")))
    m.on_trade_event({**trade("t2", "MATCHED", [(o2.clob_id, 5)]), "market": "0xc2"})
    assert gate.check(intent(cond="0xc3")).reason == "day_cap"
    run(m.cancel(o1.order_key))
    assert gate.check(intent(cond="0xc3")).ok
    # net budget: 10 - 1 (opening) - 2.5 (unsettled fill) - 2.5 (open o2 rest is 0; filled) ...
    b.max_fills_day = None
    b.realized_pnl = -4.0                                 # left = 10 - 5 - 2.5 - 2.5 = 0 -> ok; one more cent no
    assert gate.check(intent(cond="0xc4")).ok
    assert gate.check(intent(cond="0xc4", price=0.51)).reason == "net_budget"
    b.realized_pnl = -9.0
    assert gate.check(intent(cond="0xc4")).reason == "stop"
    assert gate.check(intent(cond="0xc4", side="SELL")).ok    # an exit is never refused by the money checks


def test_live_venue_is_off(tmp_path):
    m, gate, *_ = make(tmp_path, venue=LiveVenue())
    o = run(m.place(intent()))
    assert o.state == State.REJECTED and "LiveDisabled" in o.reason
    assert o.order_key not in gate.bots["b1"].open_orders
    with pytest.raises(LiveDisabled):
        run(LiveVenue().post(o))


def test_paper_twin_error_is_isolated(tmp_path):
    async def bad_twin(it):
        raise RuntimeError("twin bug")

    async def go():
        m, *_ = make(tmp_path)
        m.twin = bad_twin
        o = await m.place(intent())
        await asyncio.gather(*m.tasks, return_exceptions=True)
        await asyncio.sleep(0)
        return m, o
    m, o = run(go())
    assert o.state == State.OPEN and m.twin_errors == 1


def test_paper_venue_fill_path(tmp_path):
    venue = PaperVenue()
    m, gate, ledger, sink, clock = make(tmp_path, venue=venue)
    o = run(m.place(intent()))
    venue.fill(o, 5, statuses=("MATCHED", "CONFIRMED"))
    assert o.state == State.FILLED and len(m.book.fills) == 1
    ledger.flush()
    assert {r["state"] for r in sink.tables["order"].values()} == {"filled"}
