"""Tests of the release probe: question ranges, the BEA page parser and its guards, the order plan, the live path."""
import argparse
import asyncio
import os
import sys
from decimal import Decimal as D

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import release_probe as rp  # noqa: E402

PAGE = """<html><title>Personal Income and Outlays, September 2026</title><body><h1>Personal Income and Outlays, September 2026</h1>
<p>From the preceding month, the PCE price index for September {a} percent . Excluding food and energy, the PCE price index {b}.
From the same month one year ago, the PCE price index for September increased 3.6 percent . Excluding food and energy,
the PCE price index increased 3.1 percent from one year ago.</p>
<table><tr><td>PCE price index excluding food and energy</td><td>0.3</td><td>{t}</td></tr></table></body></html>"""

QS = ["Will Core PCE MoM be 0.0% or less in October?", "Will Core PCE MoM be 0.1% in October?",
      "Will Core PCE MoM be 0.2% in October?", "Will Core PCE MoM be 0.3% in October?",
      "Will Core PCE MoM be 0.4% or more in October?"]


def test_ranges_and_partition():
    r = [rp.parse_range(q) for q in QS]
    assert r[0] == (-rp.INF, D("0.0")) and r[2] == (D("0.2"), D("0.2")) and r[4] == (D("0.4"), rp.INF)
    assert rp.is_partition(r)
    assert rp.winner_index(r, D("0.3")) == 3 and rp.winner_index(r, D("-0.1")) == 0 and rp.winner_index(r, D("0.7")) == 4
    assert not rp.is_partition(r[:2] + r[3:])                    # a hole at 0.2
    assert not rp.is_partition(r + [r[2]])                       # an overlap
    assert rp.parse_range("Will the November 2026 unemployment rate be ≤3.8%?") == (-rp.INF, D("3.8"))
    assert rp.parse_range("Will UK annual inflation be between 3.1% and 3.3% in October?") == (D("3.1"), D("3.3"))
    assert rp.parse_range("Will monthly inflation decrease?") is None
    assert not rp.is_partition([None, r[0]])


def test_bea_parser_and_guards():
    ok = PAGE.format(a="increased 0.5", b="increased 0.3 percent", t="0.3")
    assert rp.parse_bea_pio(ok, "September", 2026) == {"core_mom": D("0.3"), "core_yoy": D("3.1")}
    assert rp.parse_bea_pio(PAGE.format(a="increased 0.5", b="also decreased 0.1 percent", t="-0.1"), "September", 2026)["core_mom"] == D("-0.1")
    assert rp.parse_bea_pio(PAGE.format(a="increased 0.5", b="was unchanged", t="0.0"), "September", 2026)["core_mom"] == D("0.0")
    with pytest.raises(ValueError):                              # the sentence and the table do not agree
        rp.parse_bea_pio(PAGE.format(a="increased 0.5", b="increased 0.3 percent", t="0.2"), "September", 2026)
    with pytest.raises(ValueError):                              # the page of another month
        rp.parse_bea_pio(ok, "October", 2026)
    with pytest.raises(ValueError):
        rp.parse_bea_pio("<html>Page not found</html>", "September", 2026)


def event(ok=True):
    ms = [dict(cid=f"c{i}", slug=f"s{i}", q=q, yes=f"Y{i}", no=f"N{i}", closed=False, range=rp.parse_range(q)) for i, q in enumerate(QS)]
    return dict(slug="ev", metric="core_mom", markets=ms, ok=ok)


def test_plan_winner_first_then_cheap_no():
    books = {"N1": dict(a={"0.90": "50"}, b={}), "N2": dict(a={"0.60": "10"}, b={}), "N4": dict(a={"0.97": "10"}, b={})}
    plan = rp.plan_orders([event()], {"core_mom": D("0.3")}, books, 0.95, D("0.3"))
    assert [(m["cid"], side) for _, m, _, side in plan] == [("c3", "YES"), ("c2", "NO"), ("c1", "NO")]
    assert rp.plan_orders([event(ok=False)], {"core_mom": D("0.3")}, books, 0.95, D("0.3")) == []
    assert rp.plan_orders([event()], {"core_mom": D("1.5")}, books, 0.95, D("0.3")) == []      # too far: a wrong number
    assert rp.plan_orders([event()], {}, books, 0.95, D("0.3")) == []


def test_side_won():
    assert rp.side_won(dict(closed=False), "YES") is None
    assert rp.side_won(dict(closed=True, outcomePrices='["0", "1"]'), "NO") == "won"
    assert rp.side_won(dict(closed=True, outcomePrices='["0", "1"]'), "YES") == "lost"


class FakeClient:
    wallet = "0xabc"

    def __init__(self):
        self.calls = []

    def create_market_order(self, **kw):
        self.calls.append(kw)
        return kw

    def post_order(self, signed):
        return dict(success=True, makingAmount=str(signed["amount"] * 0.9), takingAmount=str(signed["amount"]))


def make(tmp_path, mode, client=None, **kw):
    base = dict(release="x", mode=mode, root=str(tmp_path), cap_usd=5.0, stop_usd=12.0, min_usd=1.0, limit=0.95,
                max_surprise=0.3, poll_ms=50, poll_for_s=5, arm_s=1, user_id="u", wallet="0xabc", url="", month="",
                now_offset_s=None, late_s=30.0)
    base.update(kw)
    rel = dict(key="x", time="2030-01-01T00:00:00Z", url="http://x", parser="bea_pio", month="September", year=2026, events={})
    return rp.Probe(argparse.Namespace(**base), rel, client=client)


def test_live_orders_stay_inside_the_budget(tmp_path):
    client = FakeClient()
    p = make(tmp_path, "live", client)
    p.events, p.values = [event()], {"core_mom": D("0.3")}
    p.books = {"N1": dict(a={"0.90": "50"}, b={}), "N2": dict(a={"0.60": "10"}, b={}), "N0": dict(a={"0.5": "9"}, b={})}
    asyncio.run(p.trade())
    # 5 + 5 + 2 = the 12 USD budget; the posts run in threads, so the call sequence is not fixed
    assert sorted((c["asset_id"], c["amount"]) for c in client.calls) == [("N0", 5.0), ("N2", 2.0), ("Y3", 5.0)]
    assert all(c["cap_price"] == 0.95 and c["order_type"] == "FAK" for c in client.calls)
    assert rp.budget_left(p.state, 12.0) == pytest.approx(12 - 0.9 * 12)
    asyncio.run(p.trade())                                # a second pass: no market twice, only the budget that is left
    assert [c["asset_id"] for c in client.calls[3:]] == ["N1"] and client.calls[3]["amount"] == 1.2
    assert sum(h["usd"] for h in p.state["held"].values()) <= 12.0


def test_dry_run_and_kill_file_post_nothing(tmp_path):
    p = make(tmp_path / "a", "dry-run")
    assert p.client is None
    p.events, p.values, p.books = [event()], {"core_mom": D("0.3")}, {"Y3": dict(a={"0.5": "4"}, b={})}
    asyncio.run(p.trade())
    assert p.state["orders"] == 1 and not p.state["held"]
    client = FakeClient()
    p = make(tmp_path / "b", "live", client)
    p.events, p.values = [event()], {"core_mom": D("0.3")}
    open(p.kill_path, "w").close()
    asyncio.run(p.trade())
    assert client.calls == []


def test_a_start_after_the_release_sends_nothing(tmp_path):
    client = FakeClient()
    p = make(tmp_path, "live", client)
    p.t_rel = rp.time.time() - 3600
    assert asyncio.run(p.run()) == 0 and client.calls == [] and p.events == []


BOI_QS = ["Will the Bank of Israel decrease the Bank of Israel Interest Rate by 50+ bps at the November meeting?",
          "Will the Bank of Israel decrease the Bank of Israel Interest Rate by 25 bps at the November meeting?",
          "Will the Bank of Israel make no change to the Bank of Israel Interest Rate at the November meeting?",
          "Will the Bank of Israel increase the Bank of Israel Interest Rate by 25 bps at the November meeting?",
          "Will the Bank of Israel increase the Bank of Israel Interest Rate by 50+ bps at the November meeting?"]


def test_rate_change_questions():
    r = [rp.parse_bps(q) for q in BOI_QS]
    assert r == [(-rp.INF, D(-50)), (D(-25), D(-25)), (D(0), D(0)), (D(25), D(25)), (D(50), rp.INF)]
    assert rp.is_partition(r, D(25)) and not rp.is_partition(r[:2] + r[3:], D(25))
    assert rp.winner_index(r, D(0)) == 2 and rp.winner_index(r, D(-75)) == 0 and rp.winner_index(r, D(25)) == 3
    assert rp.parse_bps("Will the Bank of Korea hike by 50 bps or more at the November 2026 meeting?") == (D(50), rp.INF)
    assert rp.parse_bps("Will the Bank of Korea cut by 25 bps at the November 2026 meeting?") == (D(-25), D(-25))
    assert rp.parse_bps("Will the Bank of Korea hold at the November 2026 meeting?") == (D(0), D(0))
    assert rp.parse_bps("Will the bank surprise by 25 bps?") is None


def boi(rate, pub, nxt="2027-01-04T00:00:00Z"):
    return '{"currentInterest":%s,"nextInterestDate":"%s","lastPublishedDate":"%s"}' % (rate, nxt, pub)


def test_boi_api_guards():
    def rel():
        return dict(time="2026-11-23T14:00:00Z", prior_rate="3.25", meeting_date="2026-11-23",
                    last_published="2026-11-01T13:25:16.64Z")
    before = boi(3.25, "2026-11-01T13:25:16.64Z", "2026-11-23T00:00:00Z")
    r = rel()
    with pytest.raises(ValueError, match="before the decision was not seen"):     # first poll is already new: no order
        rp.parse_boi_api(boi(3.25, "2026-11-23T14:00:03.1Z"), r)
    with pytest.raises(ValueError, match="not published"):
        rp.parse_boi_api(before, r)
    assert rp.parse_boi_api(boi(3.25, "2026-11-23T14:00:03.1Z"), r) == {"rate_bps": D(0)}
    assert rp.parse_boi_api(boi(3.0, "2026-11-23T13:59:10Z"), r) == {"rate_bps": D(-25)}
    assert rp.parse_boi_api(boi(3.75, "2026-11-23T14:00:01Z"), r) == {"rate_bps": D(50)}
    with pytest.raises(ValueError, match="before the decision second"):            # an old publish time
        rp.parse_boi_api(boi(3.25, "2026-11-23T10:00:00Z"), r)
    with pytest.raises(ValueError, match="multiple of 25"):
        rp.parse_boi_api(boi(3.1, "2026-11-23T14:00:03Z"), r)
    with pytest.raises(ValueError, match="not the rate API"):
        rp.parse_boi_api("<html>busy</html>", r)
    r2 = rel()                                             # the state before must show the meeting date and the prior rate
    with pytest.raises(ValueError, match="not published"):
        rp.parse_boi_api(boi(3.25, "2026-11-01T13:25:16.64Z", "2027-01-04T00:00:00Z"), r2)
    with pytest.raises(ValueError, match="before the decision was not seen"):
        rp.parse_boi_api(boi(3.25, "2026-11-23T14:00:03Z"), r2)


# ---- central bank statements (fixtures/cb: pages of the bank sites, saved 2026-11-13) -------------------------------
import gzip  # noqa: E402
import json  # noqa: E402

CB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "cb")


def cb(name):
    with gzip.open(os.path.join(CB, name)) as fh:
        return fh.read().decode("utf-8", "replace")                # the decode of rp.fetch


def flat(page):
    """The page with plain spaces and no links, so that a test can replace a sentence of the saved page."""
    return rp.re.sub(r"</?a\b[^>]*>", "", rp.re.sub(r"&nbsp;|\xa0", " ", page))


def crel(date, prior, **kw):
    return dict(meeting_date=date, prior_rate=prior, **kw)


def test_all_open_central_bank_questions_are_a_partition():
    with open(os.path.join(CB, "gamma_questions_20261113.json")) as fh:
        events = json.load(fh)
    assert len(events) == 15
    for slug, qs in events.items():
        r = [rp.parse_bps(q) for q in qs]
        assert rp.is_partition(r, D(25)), slug
        assert sorted(r) == [(-rp.INF, D(-50)), (D(-25), D(-25)), (D(0), D(0)), (D(25), D(25)), (D(50), rp.INF)], slug


def test_rate_change_guards():
    assert rp.rate_change(crel("x", "2.50"), 0, D("2.5")) == {"rate_bps": D(0)}
    assert rp.rate_change(crel("x", "2.50"), 1, D("2.75"), "25") == {"rate_bps": D(25)}
    assert rp.rate_change(crel("x", "0"), -1, D("-0.25")) == {"rate_bps": D(-25)}
    assert rp.rate_change(crel("x", "14"), -1, None, 50) == {"rate_bps": D(-50)}
    for way, lvl, move, msg in ((0, D("2.75"), None, "a hold must give the prior rate"),      # "unchanged" at a new level
                                (0, None, None, "a hold must give the prior rate"),          # a hold with no level
                                (1, D("2.75"), 50, "do not agree"), (1, D("2.25"), None, "does not fit"),
                                (-1, D("2.50"), None, "does not fit"), (1, D("2.60"), None, "multiple of 25"),
                                (1, None, None, "no level and no size")):
        with pytest.raises(ValueError, match=msg):
            rp.rate_change(crel("x", "2.50"), way, lvl, move)
    with pytest.raises(ValueError, match="unknown decision word"):
        rp.direction("surprises")
    assert rp.level("2½") == D("2.5") and rp.level("13,75") == D("13.75") and rp.level("−0.25") == D("-0.25")


def test_bank_of_canada_page():
    page = cb("boc_fad_2026-10-28.html.gz")                      # the real statement of 2026-10-28: +25 to 2.5%
    assert rp.parse_boc_page(page, crel("2026-10-28", "2.25")) == {"rate_bps": D(25)}
    with pytest.raises(ValueError, match="not published"):       # the page of another date is never this meeting
        rp.parse_boc_page(page, crel("2026-12-09", "2.50"))
    dec = flat(page).replace('content="2026-10-28"', 'content="2026-12-09"')
    with pytest.raises(ValueError, match="do not agree|does not fit"):       # the old text at the new date, new prior
        rp.parse_boc_page(dec, crel("2026-12-09", "2.50"))
    head = dec.replace("raises the policy rate by 25 basis points to 2½%", "maintains the policy rate at 2½%")
    with pytest.raises(ValueError, match="do not agree|does not fit"):       # the heading says hold, the sentence +25
        rp.parse_boc_page(head, crel("2026-12-09", "2.50"))
    hold = head.replace("increased its target for the overnight rate by 25 basis points to 2.5%",
                        "held its target for the overnight rate at 2.5%")
    assert rp.parse_boc_page(hold, crel("2026-12-09", "2.50")) == {"rate_bps": D(0)}
    with pytest.raises(ValueError, match="a hold must give the prior rate"):
        rp.parse_boc_page(hold, crel("2026-12-09", "2.25"))
    cut = dec.replace("raises the policy rate by 25 basis points to 2½%", "lowers the policy rate by 50 basis points to 2%") \
             .replace("increased its target for the overnight rate by 25 basis points to 2.5%",
                      "reduced its target for the overnight rate by 50 basis points to 2%")
    assert rp.parse_boc_page(cut, crel("2026-12-09", "2.50")) == {"rate_bps": D(-50)}


def test_ecb_list_and_press_release(monkeypatch):
    index, pr = cb("ecb_mopo_index_20261113.html.gz"), cb("ecb_mp261029.html.gz")
    calls, answer = [], [200, pr]

    def fake_fetch(url, timeout=5.0):
        calls.append(url)
        return answer[0], answer[1], 0, 0
    monkeypatch.setattr(rp, "fetch", fake_fetch)
    with pytest.raises(ValueError, match="not published"):       # the list of 2026-11-13 has no December decision
        rp.parse_ecb_mopo(index, crel("2026-12-17", "2.50"))
    assert calls == []
    assert rp.parse_ecb_mopo(index, crel("2026-10-29", "2.50")) == {"rate_bps": D(0)}   # real: unchanged at 2.50%
    assert calls == ["https://www.ecb.europa.eu/press/pr/date/2026/html/ecb.mp261029~9a493adf17.en.html"]
    with pytest.raises(ValueError, match="a hold must give the prior rate"):
        rp.parse_ecb_mopo(index, crel("2026-10-29", "2.25"))
    dec_index = index.replace("ecb.mp261029~9a493adf17", "ecb.mp261217~0123456789")
    with pytest.raises(ValueError, match="does not name the meeting date"):  # the link is new, the text is the old one
        rp.parse_ecb_mopo(dec_index, crel("2026-12-17", "2.50"))
    answer[:] = [404, ""]
    with pytest.raises(ValueError, match="answers 404"):
        rp.parse_ecb_mopo(dec_index, crel("2026-12-17", "2.50"))
    text = rp.page_text(pr).replace("Monetary policy decisions 29 October 2026", "Monetary policy decisions 17 December 2026")
    r = crel("2026-12-17", "2.50")
    assert rp.ecb_decision(text, r) == {"rate_bps": D(0)}
    keep, rates = "decided to keep the three key ECB interest rates unchanged", "will remain unchanged at 2.50%, 2.65% and 2.90%"
    assert keep in text and rates in text
    hike = text.replace(keep, "decided to raise the three key ECB interest rates by 25 basis points")
    with pytest.raises(ValueError, match="do not agree"):        # the sentence says +25, the list says unchanged
        rp.ecb_decision(hike, r)
    assert rp.ecb_decision(hike.replace(rates, "will be increased to 2.75%, 2.90% and 3.15%"), r) == {"rate_bps": D(25)}
    with pytest.raises(ValueError, match="do not agree"):        # +25 in the sentence, +50 in the list
        rp.ecb_decision(hike.replace(rates, "will be increased to 3.00%, 3.15% and 3.40%"), r)
    cut = text.replace(keep, "decided to lower the deposit facility rate – the rate through which it steers the monetary "
                             "policy stance – by 25 basis points").replace(rates, "will be decreased to 2.25%, 2.40% and 2.65%")
    assert rp.ecb_decision(cut, r) == {"rate_bps": D(-25)}


def test_bank_of_england_feed():
    feed = cb("boe_rss_news_20261113.xml.gz")
    assert rp.parse_boe_feed(feed, crel("2026-11-05", "3.75")) == {"rate_bps": D(25)}        # real: increased to 4%
    assert rp.parse_boe_feed(feed, crel("2026-09-17", "3.75")) == {"rate_bps": D(0)}         # real: maintained at 3.75%
    with pytest.raises(ValueError, match="not published"):
        rp.parse_boe_feed(feed, crel("2026-12-17", "4.00"))
    with pytest.raises(ValueError, match="a hold must give the prior rate"):
        rp.parse_boe_feed(feed, crel("2026-09-17", "4.00"))
    item = ("<item><guid>x</guid><link>https://www.bankofengland.co.uk/monetary-policy-summary-and-minutes/2026/december-2026"
            "</link><title>{t} - December 2026 Monetary Policy Summary and Minutes</title><description>d</description>"
            "<pubDate>Thu, {d} Dec 2026 12:00:00 Z</pubDate></item>")

    def dec(title, day="17"):
        return feed.replace("<item>", item.format(t=title, d=day) + "<item>", 1)
    r = crel("2026-12-17", "4.00")
    assert rp.parse_boe_feed(dec("Bank Rate maintained at 4%"), r) == {"rate_bps": D(0)}
    assert rp.parse_boe_feed(dec("Bank Rate increased to 4.25%"), r) == {"rate_bps": D(25)}
    assert rp.parse_boe_feed(dec("Bank Rate reduced to 3.5%"), r) == {"rate_bps": D(-50)}
    with pytest.raises(ValueError, match="does not fit"):
        rp.parse_boe_feed(dec("Bank Rate reduced to 4.25%"), r)
    with pytest.raises(ValueError, match="not understood"):      # an item of the month with another publish date
        rp.parse_boe_feed(dec("Bank Rate maintained at 4%", "16"), r)
    with pytest.raises(ValueError, match="not understood"):
        rp.parse_boe_feed(dec("Monetary Policy Summary"), r)


def test_swiss_national_bank_page():
    page = cb("snb_pre_20260924.html.gz")                        # real: unchanged at 0%
    assert rp.parse_snb_page(page, crel("2026-09-24", "0")) == {"rate_bps": D(0)}
    with pytest.raises(ValueError, match="not published"):
        rp.parse_snb_page(page, crel("2026-12-10", "0"))
    with pytest.raises(ValueError, match="a hold must give the prior rate"):
        rp.parse_snb_page(page, crel("2026-09-24", "0.25"))
    dec, r = page.replace("24 September 2026", "10 December 2026"), crel("2026-12-10", "0")
    assert rp.parse_snb_page(dec, r) == {"rate_bps": D(0)}
    head, first = "leaves SNB policy rate unchanged at 0%", "is leaving the SNB policy rate unchanged at 0%"
    assert head in dec and first in dec
    hike = dec.replace(head, "raises SNB policy rate to 0.25%")
    with pytest.raises(ValueError, match="do not agree"):        # the heading says +25, the sentence says unchanged
        rp.parse_snb_page(hike, r)
    hike = hike.replace(first, "is raising the SNB policy rate by 0.25 percentage points to 0.25%")
    assert rp.parse_snb_page(hike, r) == {"rate_bps": D(25)}
    cut = dec.replace(head, "lowers SNB policy rate to −0.25%") \
             .replace(first, "is lowering the SNB policy rate by 0.25 percentage points to −0.25%")
    assert rp.parse_snb_page(cut, r) == {"rate_bps": D(-25)}


def test_brazil_copom_list():
    raw = cb("bcb_copom_20261113.json.gz")
    assert rp.parse_bcb_copom(raw, crel("2026-11-04", "13.75", meeting_no=282)) == {"rate_bps": D(0)}    # real: mantém
    assert rp.parse_bcb_copom(raw, crel("2026-09-16", "14.00", meeting_no=281)) == {"rate_bps": D(-25)}  # real: reduz
    r = crel("2026-12-09", "13.75", meeting_no=283)
    with pytest.raises(ValueError, match="not published"):
        rp.parse_bcb_copom(raw, r)
    with pytest.raises(ValueError, match="not understood"):      # the number of the meeting with another date
        rp.parse_bcb_copom(raw, crel("2026-12-09", "13.75", meeting_no=282))
    with pytest.raises(ValueError, match="not the Copom list"):
        rp.parse_bcb_copom("<html>busy</html>", r)

    def new(title):
        return json.dumps({"conteudo": [dict(nro_reuniao=283, dataReferencia="2026-12-09", titulo=title)]
                           + json.loads(raw)["conteudo"]})
    assert rp.parse_bcb_copom(new("283ª reunião - Copom mantém a taxa Selic em 13,75% a.a."), r) == {"rate_bps": D(0)}
    assert rp.parse_bcb_copom(new("283ª reunião - Copom reduz a taxa Selic para 13,25% a.a."), r) == {"rate_bps": D(-50)}
    assert rp.parse_bcb_copom(new("283ª reunião - Copom eleva a taxa Selic para 14,00% a.a."), r) == {"rate_bps": D(25)}
    with pytest.raises(ValueError, match="a hold must give the prior rate"):
        rp.parse_bcb_copom(new("283ª reunião - Copom mantém a taxa Selic em 13,50% a.a."), r)
    with pytest.raises(ValueError, match="not understood"):
        rp.parse_bcb_copom(new("283ª reunião"), r)


def test_banxico_list():
    page = cb("banxico_list_20261113.html.gz")
    assert rp.parse_banxico_list(page, crel("2026-11-05", "6.50")) == {"rate_bps": D(-25)}   # real: disminuye en 25
    assert rp.parse_banxico_list(page, crel("2026-09-24", "6.50")) == {"rate_bps": D(0)}     # real: sin cambio en 6.50
    assert rp.parse_banxico_list(page, crel("2023-03-30", "11.00")) == {"rate_bps": D(25)}   # real: se incrementa en 25
    assert rp.parse_banxico_list(page, crel("2022-11-10", "9.25")) == {"rate_bps": D(75)}
    r = crel("2026-12-17", "6.25")
    with pytest.raises(ValueError, match="not published"):
        rp.parse_banxico_list(page, r)
    with pytest.raises(ValueError, match="a hold must give the prior rate"):
        rp.parse_banxico_list(page, crel("2026-09-24", "6.25"))
    row = ('<TR><TD class=bmdateview><SPAN aria-hidden=true>17/12/26 </span></td> <TD class=bmtextview>El objetivo para la '
           'Tasa de Inter�s Interbancaria a 1 d�a (tasa objetivo) {t} <br/> <A HREF="/x.pdf"><SPAN>Texto completo'
           '</span></A> </td></tr>')

    def dec(text):
        assert "<TBODY>" in page
        return page.replace("<TBODY>", "<TBODY>" + row.format(t=text), 1)
    assert rp.parse_banxico_list(dec("se mantiene sin cambio en 6.25 por ciento"), r) == {"rate_bps": D(0)}
    assert rp.parse_banxico_list(dec("disminuye en 25 puntos base"), r) == {"rate_bps": D(-25)}
    with pytest.raises(ValueError, match="a hold must give the prior rate"):
        rp.parse_banxico_list(dec("se mantiene sin cambio en 6.50 por ciento"), r)
    with pytest.raises(ValueError, match="not understood"):
        rp.parse_banxico_list(dec("cambia"), r)


def test_bank_of_russia_page():
    page = cb("cbr_keypr_20261113.html.gz")                      # real: keeps the key rate at 14.00% (2026-10-23)
    assert rp.parse_cbr_keypr(page, crel("2026-10-23", "14.00")) == {"rate_bps": D(0)}
    r = crel("2026-12-18", "14.00")
    with pytest.raises(ValueError, match="not published"):       # the page still shows the October decision
        rp.parse_cbr_keypr(page, r)
    with pytest.raises(ValueError, match="a hold must give the prior rate"):
        rp.parse_cbr_keypr(page, crel("2026-10-23", "14.50"))
    dec = flat(page).replace("On 23 October 2026,", "On 18 December 2026,")
    assert rp.parse_cbr_keypr(dec, r) == {"rate_bps": D(0)}
    head, first = "Bank of Russia keeps the key rate at 14.00% p.a.", "decided to keep the key rate at 14.00% per annum"
    assert head in dec and first in dec
    half = dec.replace(first, "decided to cut the key rate by 50 basis points to 13.50% per annum")
    with pytest.raises(ValueError, match="do not agree"):        # the heading says keep, the sentence says cut
        rp.parse_cbr_keypr(half, r)
    cut = half.replace(head, "Bank of Russia cuts the key rate by 50 bp to 13.50% p.a.")
    assert rp.parse_cbr_keypr(cut, r) == {"rate_bps": D(-50)}
    with pytest.raises(ValueError, match="not understood"):
        rp.parse_cbr_keypr("<html>busy</html>", r)


def test_releases_json_central_banks():
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "releases.json")) as fh:
        rels = json.load(fh)
    with open(os.path.join(CB, "gamma_questions_20261113.json")) as fh:
        slugs = set(json.load(fh))
    for k in ("boc-2026-12", "bcb-2026-12", "snb-2026-12", "boe-2026-12", "ecb-2026-12", "banxico-2026-12", "cbr-2026-12"):
        r = rels[k]
        assert r["parser"] in rp.PARSERS and r["limit"] == 0.97 and r["max_surprise"] == 50, k
        assert r["time"][:10] == r["meeting_date"] and set(r["events"]) <= slugs, k
        assert set(r["events"].values()) == {"rate_bps"} and D(r["prior_rate"]) >= 0, k


@pytest.mark.parametrize("mode, sent", [("live", 2), ("dry", 3)])
def test_day_cap_counts_the_orders_of_one_burst(tmp_path, monkeypatch, mode, sent):
    """Control 4: cap 2 fills per ET day; the orders of one burst count. Dry mode only logs day_cap_dry."""
    monkeypatch.setenv("DAY_CAP_MODE", mode)
    client = FakeClient()
    p = make(tmp_path, "live", client, max_fills_day=2)
    p.events, p.values = [event()], {"core_mom": D("0.3")}
    p.books = {"N1": dict(a={"0.90": "50"}, b={}), "N2": dict(a={"0.60": "10"}, b={}), "N0": dict(a={"0.5": "9"}, b={})}
    asyncio.run(p.trade())
    assert len(client.calls) == sent
    from _core import market_cap
    import time
    assert p.state["day_fills"] == {market_cap.et_day(time.time()): sent}
