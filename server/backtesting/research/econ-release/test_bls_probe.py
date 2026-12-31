"""Tests of bls_probe.py: events from Gamma, the order plan (winner YES, dead NO, edge, cap), the per-release caps,
the hard loss budget, one shot per market, dry run, kill file, dead socket, the claim, the page path with file://,
the state written before the answers, the reconcile of lost answers, the hold release and the report."""
import argparse
import asyncio
import json
import os
import sys
import time
import zlib
from decimal import Decimal as D
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import bls_probe as bp  # noqa: E402

FIX = HERE / "fixtures" / "bls"
EVENTS = json.loads((FIX / "gamma_events_20261113.json").read_text())


def jolts_event():
    return bp.event_from_gamma(EVENTS["jolts-job-openings-october-2026"], "jolts_k")


def test_all_seven_events_are_partitions():
    metrics = {"jolts-job-openings-october-2026": "jolts_k", "how-many-jobs-added-in-november-2026": "nfp_k",
               "november-unemployment-rate-2026": "u3", "core-cpi-mom-november-2026": "core_mom",
               "core-cpi-yoy-november-2026": "core_yoy", "november-inflation-us-annual": "cpi_yoy",
               "november-inflation-us-monthly": "cpi_mom"}
    for slug, metric in metrics.items():
        month = "October" if slug.startswith("jolts") else "November"
        ev = bp.event_from_gamma(EVENTS[slug], metric, month, 2026)
        assert ev["ok"], (slug, ev["why"])
        assert bp.event_from_gamma(EVENTS[slug], metric, "December", 2026)["why"] == "event_month_mismatch"
        assert all(m["min_size"] == 5 and m["fee"] == 0.05 for m in ev["markets"])
    e = dict(EVENTS["jolts-job-openings-october-2026"], description="no tie rule here")
    assert bp.event_from_gamma(e, "jolts_k")["why"] == "not_a_partition"
    e = json.loads(json.dumps(EVENTS["jolts-job-openings-october-2026"]))
    e["markets"][3]["closed"] = True
    assert bp.event_from_gamma(e, "jolts_k")["why"] == "a_market_is_closed"


def books_for(ev, yes=None, no=None):
    """YES/NO asks per market index: {i: price}."""
    b = {}
    for i, m in enumerate(ev["markets"]):
        b[m["yes"]] = dict(a={str((yes or {}).get(i, 0.99)): "100"}, b={})
        b[m["no"]] = dict(a={str((no or {}).get(i, 0.98)): "100"}, b={})
    return b


def test_plan_takes_the_winner_and_the_dead_favourite():
    ev = jolts_event()
    # value 7,523 -> bracket 4 (7.5M to 7.6M). The market had bracket 3 as favourite: its NO is cheap (stale YES bid)
    books = books_for(ev, yes={4: 0.30, 3: 0.55}, no={3: 0.50, 2: 0.96, 5: 0.93})
    cands, skipped = bp.plan_bls([ev], {"jolts_k": D(7523)}, books)
    assert skipped == []
    got = [(c["market"]["q"].split(" be ")[1], c["side"], c["ask"]) for c in cands]
    assert got == [("between 7.5M and 7.6M in October?", "YES", 0.30), ("between 7.4M and 7.5M in October?", "NO", 0.50),
                   ("between 7.6M and 7.7M in October?", "NO", 0.93)]
    assert cands[0]["winner"] and cands[0]["limit"] == 0.32 and cands[0]["amount"] == 1.6
    assert all(c["edge"] >= 0.02 for c in cands)
    # the YES of a loser is never bought; a NO over the cap (0.96) is not a candidate
    assert not any(c["side"] == "YES" and not c["winner"] for c in cands)


def test_plan_guards():
    ev = jolts_event()
    books = books_for(ev, yes={4: 0.30})
    assert bp.plan_bls([ev], {}, books)[0] == []                                          # no number
    c, s = bp.plan_bls([ev], {"jolts_k": D(9000)}, books)                                 # far outside: a parse error
    assert c == [] and s[0]["why"] == "value_far_outside_the_brackets"
    bad = dict(ev, ok=False, why="not_a_partition")
    assert bp.plan_bls([bad], {"jolts_k": D(7523)}, books)[1][0]["why"] == "not_a_partition"
    edge_too_small = books_for(ev, yes={4: 0.97})                                         # over the cap
    assert bp.plan_bls([ev], {"jolts_k": D(7523)}, edge_too_small)[0] == []


class FakeClient:
    wallet = "0xabc"

    def __init__(self, fill=True):
        self.calls, self.fill = [], fill

    def create_market_order(self, **kw):
        self.calls.append(kw)
        return kw

    def order_hash(self, signed):
        return "0xhash" + signed["asset_id"]

    def post_order(self, signed):
        if not self.fill:
            return dict(success=False, errorMsg="no orders found to match with FAK order")
        price = 0.9 * signed["cap_price"]                       # a fill under the limit
        return dict(success=True, makingAmount=str(signed["amount"]), takingAmount=str(round(signed["amount"] / price, 4)))


def make(tmp_path, mode, client=None, **kw):
    base = dict(release="jolts-test", mode=mode, root=str(tmp_path), stop_usd=5.0, release_cap_usd=5.0, max_orders=3,
                cap=0.95, slip=0.02, min_edge=0.02, poll_for_s=5, hot_s=30, order_deadline_s=30, late_s=30, arm_s=1,
                warm_s=20, twin_delay_ms=12,
                claims=str(tmp_path / "claims"), user_id="u", wallet="0xabc", path=None, month="", now_offset_s=None)
    base.update(kw)
    args = argparse.Namespace(**base)
    args.limit, args.cap_usd, args.min_usd, args.max_surprise, args.poll_ms, args.url = \
        args.cap, args.release_cap_usd, 1.0, 0.3, 1000.0, ""
    rel = dict(key="jolts-test", time="2030-01-01T15:00:00Z", code="jolts", month="October", year=2026,
               title="JOB OPENINGS AND LABOR TURNOVER", parser="bls_jolts",
               paths={"archive": (tmp_path / "archive.htm.gz").as_uri(), "full": (tmp_path / "full.htm").as_uri()},
               events={"jolts-job-openings-october-2026": "jolts_k"})
    p = bp.BlsProbe(args, rel, client=client)
    p.last_pong = time.time()                                   # a live socket
    return p


def ready(p, books):
    p.events, p.values, p.books = [jolts_event()], {"jolts_k": D(7523)}, books


def lines(p):
    """The log lines written so far (the gzip file is still open: read what the sync flush gave)."""
    if not p.fh.closed:
        p.fh.flush()
    out = []
    for f in Path(p.args.root).glob("release_*.jsonl.gz"):
        data = zlib.decompressobj(16 + zlib.MAX_WBITS).decompress(f.read_bytes())
        out += [json.loads(x) for x in data.decode().splitlines() if x.strip()]
    return out


def test_live_orders_respect_the_release_caps_and_the_budget(tmp_path):
    client = FakeClient()
    p = make(tmp_path, "live", client)
    ev = jolts_event()
    # 4 candidates, worst case: YES 0.30 (1.66), NO 0.50 (2.67), NO 0.60 (3.16), NO 0.70 (3.66)
    ready(p, books_for(ev, yes={4: 0.30}, no={3: 0.50, 2: 0.60, 5: 0.70}))
    asyncio.run(p.trade())
    sent = sorted(c["asset_id"] for c in client.calls)
    assert sent == sorted([ev["markets"][4]["yes"], ev["markets"][3]["no"]])          # 1.66 + 2.67 <= 5; + 3.16 > 5
    assert all(c["order_type"] == "FAK" and c["side"] == "BUY" for c in client.calls)
    assert all(c["max_spend"] >= c["amount"] and c["amount"] / c["cap_price"] >= 5 - 1e-9 for c in client.calls)
    assert p.release_used <= 5.0 and len(p.state["held"]) == 2 and p.state["unknown"] == []
    assert bp.bls_budget_left(p.state, 5.0) >= 0
    recs = [r for r in lines(p) if r["k"] == "order"]
    assert sum(1 for r in recs if not r["paper_only"]) == 2
    assert {r["why"] for r in recs if r["paper_only"]} == {"release_cap"}
    assert all("paper" in r and "book" in r for r in recs)
    asyncio.run(p.trade())                                                           # a second pass: nothing twice
    assert len(client.calls) == 2


def test_max_orders_and_the_hard_budget(tmp_path):
    client = FakeClient()
    p = make(tmp_path, "live", client, max_orders=1)
    ev = jolts_event()
    ready(p, books_for(ev, yes={4: 0.30}, no={3: 0.40}))
    asyncio.run(p.trade())
    assert len(client.calls) == 1 and client.calls[0]["asset_id"] == ev["markets"][4]["yes"]
    client = FakeClient()
    p = make(tmp_path / "b", "live", client)
    p.state["held"]["x:YES"] = dict(usd=4.0, shares=5, slug="s", event="e", side="YES", cid="x", t=0)
    ready(p, books_for(ev, yes={4: 0.30}, no={3: 0.40}))                             # 1 USD left: nothing fits
    asyncio.run(p.trade())
    assert client.calls == [] and {r["why"] for r in lines(p) if r["k"] == "order"} == {"no_budget"}


def test_a_lost_answer_stays_at_risk(tmp_path):
    class Broken(FakeClient):
        def post_order(self, signed):
            raise TimeoutError("lost")
    p = make(tmp_path, "live", Broken())
    ready(p, books_for(jolts_event(), yes={4: 0.30}))
    asyncio.run(p.trade())
    assert len(p.state["unknown"]) == 1 and p.state["unknown"][0]["usd"] == 1.66 and p.state["unknown"][0]["order_id"]
    assert bp.bls_budget_left(p.state, 5.0) == pytest.approx(5 - 1.66)
    u = p.state["unknown"][0]
    assert u["token"] and u["cond"] and u["t"] > 0                    # enough to reconcile it from our CLOB trades


def test_a_kill_is_not_a_fill(tmp_path):
    p = make(tmp_path, "live", FakeClient(fill=False))
    ready(p, books_for(jolts_event(), yes={4: 0.30}))
    asyncio.run(p.trade())
    assert p.state["held"] == {} and p.state["unknown"] == [] and p.state["orders"] == 1
    assert p.state["done"] == [f"{jolts_event()['markets'][4]['cid']}:YES"]          # killed: one shot, kept


@pytest.mark.parametrize("setup, why", [("kill", "kill_file"), ("socket", "socket_not_live"), ("late", "after_the_order_deadline")])
def test_no_post_when_a_guard_fails(tmp_path, setup, why):
    client = FakeClient()
    p = make(tmp_path, "live", client)
    ready(p, books_for(jolts_event(), yes={4: 0.30}))
    if setup == "kill":
        open(p.kill_path, "w").close()
    elif setup == "socket":
        p.last_pong = time.time() - 10
        p.last_frame = time.time()                       # data frames do not count: the PING must be answered
    else:
        p.t_rel = time.time() - 31                         # the order deadline is T + 30 s
    asyncio.run(p.trade())
    assert client.calls == [] and {r["why"] for r in lines(p) if r["k"] == "order"} == {why}


def test_dry_run_posts_nothing_and_logs_the_paper_twin(tmp_path):
    p = make(tmp_path, "dry-run")
    assert p.client is None
    ready(p, books_for(jolts_event(), yes={4: 0.30}, no={3: 0.50}))
    asyncio.run(p.trade())
    recs = [r for r in lines(p) if r["k"] == "order"]
    assert len(recs) == 2 and not any(r["paper_only"] for r in recs)
    assert recs[0]["paper"]["shares"] == pytest.approx(1.6 / 0.30, rel=1e-3)        # the twin fills at the 0.30 ask
    assert p.state["held"] == {} and p.state["orders"] == 2


def test_a_second_probe_cannot_take_a_held_release(tmp_path):
    p = make(tmp_path, "dry-run")
    assert p.claim()
    other = make(tmp_path / "x", "dry-run", claims=str(tmp_path / "claims"))
    other.claim_path.write_text(json.dumps(dict(pid=os.getppid(), mode="live")))     # a live process holds it
    assert not other.claim()
    p.unclaim()


def test_a_live_probe_takes_the_claim_of_a_dry_run(tmp_path):
    claims = str(tmp_path / "claims")
    live = make(tmp_path / "l", "live", FakeClient(), claims=claims)
    live.claim_path.parent.mkdir(parents=True)
    live.claim_path.write_text(json.dumps(dict(pid=os.getppid(), mode="dry-run")))   # a dry run holds it
    assert live.claim() and live.own_claim()
    live.unclaim()
    dry = make(tmp_path / "d", "dry-run", claims=claims)
    assert dry.claim() and dry.own_claim()
    # another process (a live probe) takes it: the dry run sees that it lost it and sends no BLS request
    dry.claim_path.write_text(json.dumps(dict(pid=os.getppid(), mode="live")))
    assert not dry.own_claim() and not dry.claim()                                 # and never takes it back
    asyncio.run(dry.warm_bls())
    assert dry.pages == {} and [r["why"] for r in lines(dry) if r["k"] == "exit"] == ["another_probe_holds_the_release",
                                                                                     "claim_lost"]


def test_a_claim_of_a_used_again_pid_is_stale(tmp_path, monkeypatch):
    p = make(tmp_path, "live", FakeClient())
    p.claim_path.parent.mkdir(parents=True)
    p.claim_path.write_text(json.dumps(dict(pid=os.getppid(), start="1", mode="live")))
    monkeypatch.setattr(bp.bls, "proc_start", lambda pid: "999")                   # the pid runs another process
    assert p.claim() and p.own_claim()
    p.unclaim()


def test_the_state_is_on_disk_before_the_answer(tmp_path):
    seen = []

    class Slow(FakeClient):
        def post_order(self, signed):
            seen.append(json.loads(Path(tmp_path / "state.json").read_text())["unknown"])   # a crash here
            return super().post_order(signed)
    p = make(tmp_path, "live", Slow())
    ready(p, books_for(jolts_event(), yes={4: 0.30}))
    asyncio.run(p.trade())
    assert len(seen) == 1 and len(seen[0]) == 1 and seen[0][0]["usd"] == 1.66
    assert len(p.state["held"]) == 1 and p.state["unknown"] == []


def test_a_signing_error_is_not_at_risk(tmp_path):
    class NoSign(FakeClient):
        def create_market_order(self, **kw):
            raise ValueError("bad tick")
    p = make(tmp_path, "live", NoSign())
    ready(p, books_for(jolts_event(), yes={4: 0.30}))
    asyncio.run(p.trade())
    assert p.state["unknown"] == [] and len(p.state["done"]) == 1 and bp.bls_budget_left(p.state, 5.0) == 5.0


def test_an_unknown_order_is_not_sent_again(tmp_path):
    client = FakeClient()
    p = make(tmp_path, "live", client)
    ev = jolts_event()
    key = f"{ev['markets'][4]['cid']}:YES"
    p.state["unknown"].append(dict(cid=key, tid=key, usd=1.66, token=ev["markets"][4]["yes"], t=time.time()))
    ready(p, books_for(ev, yes={4: 0.30}))
    asyncio.run(p.trade())
    assert client.calls == [] and {r["why"] for r in lines(p) if r["k"] == "order"} == {"already_sent"}


def test_reconcile_moves_unknown_orders_by_our_trades(tmp_path):
    class Trades(FakeClient):
        def get_trades(self, params):
            return [dict(asset_id="T1", taker_order_id="0xo1", trader_side="TAKER", size="5", price="0.3",
                         match_time=str(int(time.time()) - 100)),
                    dict(asset_id="T9", taker_order_id="0xother", trader_side="TAKER", size="5", price="0.5",
                         match_time=str(int(time.time())))]
    p = make(tmp_path, "live", Trades())
    old, new = time.time() - 100, time.time()
    p.state["unknown"] = [
        dict(cid="c1:YES", tid="c1:YES", usd=1.66, token="T1", order_id="0xo1", cond="c1", side="YES", slug="s",
             event="e", fee=0.05, t=old),                                                # filled: held
        dict(cid="c2:NO", tid="c2:NO", usd=2.0, token="T2", cond="c2", side="NO", t=old),   # no trade, old: no fill
        dict(cid="c3:NO", tid="c3:NO", usd=2.0, token="T3", cond="c3", side="NO", t=new),   # no trade yet: keep
        dict(cid="c4:NO", tid="c4:NO", usd=2.0, token="T4", posted=False, t=new),           # never posted
        dict(cid="c5:NO", tid="c5:NO", usd=1.0, t=old)]                                     # old entry: no token, keep
    asyncio.run(p.reconcile())
    assert p.state["held"]["c1:YES"]["shares"] == 5 and p.state["held"]["c1:YES"]["spent"] == 1.5
    assert set(p.state["done"]) == {"c2:NO", "c4:NO"}
    assert [u["tid"] for u in p.state["unknown"]] == ["c3:NO", "c5:NO"]

    class Down(FakeClient):
        def get_trades(self, params):
            raise TimeoutError("clob down")
    q = make(tmp_path / "q", "live", Down())
    q.state["unknown"] = [dict(cid="c2:NO", tid="c2:NO", usd=2.0, token="T2", t=old)]
    asyncio.run(q.reconcile())
    assert len(q.state["unknown"]) == 1                                             # cannot read: stays at risk


def test_trades_fill_without_an_order_id_takes_our_taker_trades_after_the_send():
    rows = [dict(asset_id="T", trader_side="TAKER", size="5", price="0.4", match_time="1000"),
            dict(asset_id="T", trader_side="MAKER", size="5", price="0.4", match_time="1000"),
            dict(asset_id="T", trader_side="TAKER", size="5", price="0.4", match_time="900")]
    assert bp.trades_fill(rows, "T", None, 999.0) == (2.0, 5.0)


def test_the_hold_of_a_priced_winner_is_released():
    h = dict(usd=4.52, shares=5.0)
    assert bp.hold_risk(h, 0.5) == 4.52 and bp.hold_risk(h, None) == 4.52
    assert bp.hold_risk(h, 0.99) == 0.0
    assert bp.hold_risk(dict(usd=4.9, shares=5.0), 0.96) == pytest.approx(0.1)
    st = dict(loss_usd=0.0, held={"a": dict(usd=4.52, shares=5, risk=0.0)}, unknown=[])
    assert bp.bls_budget_left(st, 5.0) == 5.0


def test_check_held_releases_the_hold_and_a_lost_fill_writes_the_kill_file(tmp_path, monkeypatch):
    p = make(tmp_path, "dry-run")
    p.state["held"] = {"w:YES": dict(usd=4.52, shares=5, slug="s", event="ev", side="YES", cid="w", t=0),
                       "l:YES": dict(usd=1.66, shares=5, slug="s", event="ev", side="YES", cid="l", t=0)}
    markets = [dict(conditionId="w", closed=False, outcomePrices='["0.995", "0.005"]'),
               dict(conditionId="l", closed=True, outcomePrices='["0", "1"]')]
    monkeypatch.setattr(bp, "get_json", lambda url, params: [dict(markets=markets)])
    asyncio.run(p.check_held())
    assert p.state["held"]["w:YES"]["risk"] == 0.0 and "l:YES" not in p.state["held"]
    assert p.state["loss_usd"] == 1.66 and os.path.exists(p.kill_path)
    assert bp.bls_budget_left(p.state, 5.0) == pytest.approx(5 - 1.66)


def test_warm_reads_all_addresses_and_self_checks_the_prior_month(tmp_path):
    p = make(tmp_path, "dry-run")
    (tmp_path / "full.htm").write_bytes(__import__("gzip").decompress((FIX / "jolts_11032026.htm.gz").read_bytes()))
    assert p.claim()
    asyncio.run(p.warm_bls())                         # target October: the current page shows September
    checks = [r for r in lines(p) if r["k"] == "selfcheck"]
    assert checks == [dict(checks[0], path="full", month="September", ok=True, values={"jolts_k": "7523"})]
    assert {r["path"]: r["status"] for r in lines(p) if r["k"] == "poll"} == {"archive": 404, "full": 200}
    assert bp.prior_month("January", 2027) == ("December", 2026) and bp.prior_month("October", 2026) == ("September", 2026)
    p.unclaim()


def test_order_deadline_is_30_s_by_default():
    a = bp.parse_args(["--release", "x", "--root", "/tmp/x"])
    assert a.order_deadline_s == 30 and a.warm_s == 20


def test_a_start_after_the_release_sends_nothing(tmp_path):
    client = FakeClient()
    p = make(tmp_path, "live", client)
    p.t_rel = time.time() - 3600
    assert asyncio.run(p.run()) == 0 and client.calls == [] and p.events == []


def test_the_page_path_finds_the_number_after_the_404(tmp_path):
    p = make(tmp_path, "dry-run", month="September")
    p.pages = {name: bp.bls.Page(url, None) for name, url in p.paths.items()}
    res, out = p.fetch_and_parse("archive")
    assert res["status"] == 404 and out["values"] is None
    (tmp_path / "archive.htm.gz").write_bytes((FIX / "jolts_11032026.htm.gz").read_bytes())
    res, out = p.fetch_and_parse("archive")
    assert res["status"] == 200 and out["month_ok"] and out["values"] == {"jolts_k": D(7523)}
    p.log_poll("archive", res, out, "poll")
    assert [r for r in lines(p) if r["k"] == "poll"][0]["values"] == {"jolts_k": "7523"}


def report_lines(order_extra=None, frames=None):
    T = 1000.0
    us = lambda s: int((T + s) * 1e6)                                                   # noqa: E731
    ev = dict(k="event", slug="e", metric="jolts_k", markets=[
        dict(q="A", yes="YA", no="NA", range=["-Infinity", "7499"], fee=0.05, cid="cA"),
        dict(q="B", yes="YB", no="NB", range=["7500", "Infinity"], fee=0.05, cid="cB")])
    order = dict(k="order", r=us(2.08), q="B", side="YES", ask=0.30, limit=0.32, amount=1.6, edge=0.69,
                 paper_only=False, s_after_release=2.03, send=us(2.04), recv=us(2.08), post_ms=40,
                 answer=dict(success=True, makingAmount="1.6", takingAmount="5.3333"), paper=dict(usd=1.6, shares=5.3333))
    order.update(order_extra or {})
    out = [dict(k="start", r=us(-200), release="x", mode="live", t_release=T, twin_delay_ms=12), ev,
           dict(k="snap", r=us(-30), at=-30, books={"YB": dict(bids=[[0.28, 50]], asks=[[0.30, 100], [0.31, 1]]),
                                                   "NA": dict(bids=[[0.40, 10]], asks=[[0.45, 10]])}),
           dict(k="poll", r=us(1.0), path="archive", phase="poll", status=404, s_after=1.0, send=us(0.95)),
           dict(k="poll", r=us(2.0), path="archive", phase="poll", status=200, month_ok=True, values={"jolts_k": "7523"},
                s_after=2.0, send=us(1.95), ttfb=us(1.99)),
           dict(k="number", r=us(2.0), path="archive", values={"jolts_k": "7523"}, recv=us(2.0), s_after_release=2.0),
           dict(k="f", r=us(-0.5), m=dict(event_type="price_change", price_changes=[]))]
    out += frames if frames is not None else [
        dict(k="f", r=us(2.2), m=dict(event_type="last_trade_price", asset_id="YA", side="BUY", price="0.6", size="5")),
        dict(k="f", r=us(2.3), m=dict(event_type="last_trade_price", asset_id="YB", side="BUY", price="0.29", size="9")),
        dict(k="f", r=us(2.6), m=dict(event_type="last_trade_price", asset_id="YB", side="BUY", price="0.30", size="50")),
        dict(k="f", r=us(2.5), m=dict(event_type="price_change", price_changes=[
            dict(asset_id="YB", side="SELL", price="0.30", size="0"), dict(asset_id="YB", side="SELL", price="0.31", size="0"),
            dict(asset_id="YB", side="SELL", price="0.97", size="40"), dict(asset_id="YB", side="BUY", price="0.95", size="40")])),
        dict(k="f", r=us(80), m=dict(event_type="price_change", price_changes=[]))]
    out += [dict(k="plan", r=us(2.03), n=1, skipped=[]), order]
    return out


def test_report_timings_rival_and_markouts():
    import bls_report
    rep = bls_report.report(report_lines())
    a = rep["paths"]["archive"]
    assert a["first_new"] == 2.0 and rep["number"]["s_after"] == 2.0
    assert a["last_old_send"] == 0.95 and a["first_new_send"] == 1.95 and a["first_new_ttfb"] == 1.99
    # 0.29 was not a level of the book at T - 1 s; YA is not informed; 0.30 x 50 took a stale level
    assert rep["first_rival_informed_print"]["asset"] == "YB" and rep["first_rival_informed_print"]["s_after"] == 2.6
    o = rep["orders"][0]
    assert o["send"] == 2.04 and o["fill"]["price"] == 0.3 and o["decided"] == 2.03
    fee_c = 100 * 0.05 * 0.3 * 0.7
    assert o["markout_live_c"]["1s"] == pytest.approx(66.0 - fee_c)
    assert o["markout_live_c"]["settle_if_right_c"] == pytest.approx(70.0 - fee_c)
    assert o["split_60s_c"]["spread"] == pytest.approx(-1.0) and o["split_60s_c"]["move"] == pytest.approx(67.0)
    assert o["twin"]["shares"] > 0 and o["t_twin"] == 2.06                                # half of the answer time
    assert o["twin_slow"]["shares"] == 0                                                   # the stale asks left at 2.5
    assert rep["summary"] == dict(live_orders=1, live_fills=1, twin_fills=1, twin_slow_fills=0)
    rep = bls_report.report(report_lines(), outcomes={"cB": (1, 0)})
    assert rep["orders"][0]["markout_live_c"]["settle_c"] == pytest.approx(70.0 - fee_c)


def test_report_gives_no_live_markout_to_an_order_with_no_fill_and_drops_our_own_print():
    import bls_report
    T = 1000.0
    us = lambda s: int((T + s) * 1e6)                                                   # noqa: E731
    frames = [dict(k="f", r=us(2.07), m=dict(event_type="last_trade_price", asset_id="YB", side="BUY", price="0.30",
                                             size="5.3333")),                           # our own fill
              dict(k="f", r=us(80), m=dict(event_type="price_change", price_changes=[]))]
    rep = bls_report.report(report_lines(frames=frames))
    assert rep["first_rival_informed_print"] is None
    killed = dict(answer=dict(success=False, errorMsg="no match"))
    o = bls_report.report(report_lines(order_extra=killed))["orders"][0]
    assert o["fill"]["shares"] == 0 and "markout_live_c" not in o and "split_60s_c" not in o
    assert o["twin"]["shares"] > 0 and "markout_twin_c" in o                              # the twin is reported apart
    late = bls_report.report(report_lines(frames=[dict(k="f", r=us(30), m=dict(event_type="price_change",
                                                                             price_changes=[]))]))["orders"][0]
    assert late["markout_live_c"]["60s"] is None and late["markout_live_c"]["truncated"]