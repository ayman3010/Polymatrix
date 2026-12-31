"""Tests of bls.py: the parsers on raw BLS release pages (fixtures/bls, from www.bls.gov/news.release/archives and
the current pages of 2026-11-13), the guards, the bracket ranges with their edges, the order size and the fetch rules."""
import gzip
import json
import os
import sys
from decimal import Decimal as D
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import bls  # noqa: E402
import release_probe as rp  # noqa: E402

FIX = HERE / "fixtures" / "bls"


def page(name: str) -> str:
    return bls.decode_body(gzip.open(FIX / f"{name}.htm.gz").read())


def gamma(slug: str) -> dict:
    return json.loads((FIX / "gamma_events_20261113.json").read_text())[slug]


# ---- the parsers on past releases (the values that the markets resolved on) -----------------------------------------
@pytest.mark.parametrize("name, month, want", [
    ("cpi_09112026", "August", dict(cpi_mom="0.4", cpi_yoy="3.4", core_mom="0.3", core_yoy="2.4")),
    ("cpi_10142026", "September", dict(cpi_mom="0.6", cpi_yoy="3.7", core_mom="0.3", core_yoy="2.6")),
    ("cpi_11102026", "October", dict(cpi_mom="0.4", core_mom="0.3")),          # no Oct 2025 data: no 12-month change
    ("cpi.nr0_20261113", "October", dict(cpi_mom="0.4", core_mom="0.3")),      # current page: Table A + sentences
])
def test_cpi(name, month, want):
    out = bls.parse_cpi(page(name), month, 2026)
    assert {k: str(v) for k, v in out["values"].items()} == want


@pytest.mark.parametrize("name, month, nfp, u3", [
    ("empsit_09042026", "August", "162", "4.1"),
    ("empsit_10022026", "September", "29", "4.2"),     # headline form "Both nonfarm payroll employment (+29,000) and ..."
    ("empsit_11062026", "October", "165", "4.1"),
])
def test_empsit(name, month, nfp, u3):
    out = bls.parse_empsit(page(name), month, 2026)
    assert {k: str(v) for k, v in out["values"].items()} == dict(nfp_k=nfp, u3=u3)
    f = out["fields"]
    assert f["nfp_k"]["summary_b"] == f["nfp_k"]["table_b1"] == D(nfp) and f["u3"]["table_a15"] == f["u3"]["summary_a"]


@pytest.mark.parametrize("name, month, level", [
    ("jolts_09012026", "July", "7271"), ("jolts_09292026", "August", "7079"), ("jolts_11032026", "September", "7523")])
def test_jolts(name, month, level):
    out = bls.parse_jolts(page(name), month, 2026)
    assert {k: str(v) for k, v in out["values"].items()} == dict(jolts_k=level)
    assert out["fields"]["jolts_k"]["table_a"] == D(level)


def test_one_field_is_not_enough():
    # the text pages hold only the headline: no table, so no number
    assert bls.parse_empsit(page("empsit.nr0_20261113"), "October", 2026)["values"] == {}
    assert bls.parse_jolts(page("jolts.nr0_20261113"), "September", 2026)["values"] == {}
    # a table page with no release title is not read at all
    with pytest.raises(ValueError, match="title"):
        bls.parse_jolts(page("jolts.t01_20261113"), "September", 2026)


def test_the_page_of_another_month_gives_nothing():
    for fn, name, month in ((bls.parse_cpi, "cpi_10142026", "October"), (bls.parse_empsit, "empsit_11062026", "November"),
                            (bls.parse_jolts, "jolts_11032026", "October")):
        with pytest.raises(ValueError, match="title"):
            fn(page(name), month, 2026)


def test_cpi_tables_that_do_not_agree_give_no_number():
    text = bls.page_text(page("cpi_10142026"))
    row = "All items 0.9 0.6 0.5 -0.4 0.1 0.4 0.6 3.7"
    assert row in text
    out = bls.parse_cpi(text.replace(row, "All items 0.9 0.6 0.5 -0.4 0.1 0.4 0.5 3.7", 1), "September", 2026)
    assert "cpi_mom" not in out["values"] and out["values"]["core_mom"] == D("0.3")      # the other metrics stay
    # Table A header names another month in the last column: Table A is not used, Table 1 + sentence alone are not enough
    head = "Sep. 2026 Mar. 2026 Apr. 2026 May 2026 Jun. 2026 Jul. 2026 Aug. 2026 Sep. 2026 All items"
    assert head in text
    out = bls.parse_cpi(text.replace(head, head.replace("Aug. 2026 Sep. 2026 All", "Aug. 2026 Aug. 2026 All"), 1),
                        "September", 2026)
    assert out["values"] == {}


def test_jolts_and_payroll_internal_checks():
    text = bls.page_text(page("jolts_11032026"))
    row = "Total 7,169 7,182 7,335 7,190 7,523 333"
    assert row in text
    assert bls.parse_jolts(text.replace(row, "Total 7,169 7,182 7,335 7,190 7,523 343"), "September", 2026)["values"] == {}
    assert bls.parse_jolts(text.replace("Total 7,169 7,190 7,523", "Total 7,169 7,190 7,524"), "September", 2026)["values"] == {}
    text = bls.page_text(page("empsit_11062026"))
    row = "Total nonfarm 159,355 158,910 159,254 160,277 158,408 159,068 159,128 159,293 165"
    assert row in text
    out = bls.parse_empsit(text.replace(row, row.replace("159,293 165", "159,303 165")), "October", 2026)
    assert "nfp_k" not in out["values"] and out["values"]["u3"] == D("4.1")
    out = bls.parse_empsit(text.replace("Total nonfarm -140 186 60 165", "Total nonfarm -140 186 60 166"), "October", 2026)
    assert "nfp_k" not in out["values"]


def test_title_and_any_release_month():
    t = bls.page_text(page("cpi.nr0_20261113"))
    assert bls.title_ok(t, "CONSUMER PRICE INDEX", "October", 2026)
    assert not bls.title_ok(t, "CONSUMER PRICE INDEX", "November", 2026)
    assert bls.names_month(t, "October", 2026) and not bls.names_month(t, "November", 2026)
    assert bls.month_index("Sept.") == 9 and bls.month_index("June") == 6 and bls.month_index("Foo") is None


# ---- bracket ranges -----------------------------------------------------------------------------------------------
def ranges_of(slug: str, count: bool):
    e = gamma(slug)
    tie = bls.TIE_HIGH.search(e["description"]) is not None
    qs = [m["question"] for m in e["markets"]]
    return tie, [bls.parse_count_range(q, tie) if count else rp.parse_range(q) for q in qs]


def test_jolts_brackets_and_edges():
    tie, r = ranges_of("jolts-job-openings-october-2026", True)
    assert tie and rp.is_partition(r, D(1))
    assert r[0] == (-bls.INF, D(7199)) and r[1] == (D(7200), D(7299)) and r[-1] == (D(7800), bls.INF)
    w = lambda v: rp.winner_index(r, D(v))                                        # noqa: E731
    assert (w(7199), w(7200), w(7299), w(7300), w(7523), w(7799), w(7800), w(9000)) == (0, 1, 1, 2, 4, 6, 7, 7)
    # without the tie rule, "between a and b" includes both bounds: neighbours overlap, the event is not traded
    r2 = [bls.parse_count_range(m["question"], False) for m in gamma("jolts-job-openings-october-2026")["markets"]]
    assert not rp.is_partition(r2, D(1))


def test_payroll_brackets_and_edges():
    tie, r = ranges_of("how-many-jobs-added-in-november-2026", True)
    assert tie and rp.is_partition(r, D(1))
    w = lambda v: rp.winner_index(r, D(v))                                        # noqa: E731
    assert (w(-92), w(24), w(25), w(49), w(50), w(149), w(150), w(400)) == (0, 0, 1, 1, 2, 5, 6, 6)


@pytest.mark.parametrize("slug, cases", [
    ("core-cpi-mom-november-2026", {"0.1": 0, "-0.2": 0, "0.2": 1, "0.6": 5, "0.7": 6, "1.1": 6}),
    ("core-cpi-yoy-november-2026", {"2.3": 0, "2.4": 1, "3.1": 8, "3.2": 9}),
    ("november-inflation-us-annual", {"3.3": 0, "3.4": 1, "4.3": 10, "4.4": 11}),
    ("november-inflation-us-monthly", {"-0.3": 0, "-0.2": 1, "0.0": 3, "0.5": 8, "0.6": 9}),
    ("november-unemployment-rate-2026", {"3.8": 0, "3.9": 1, "4.1": 3, "4.5": 7, "4.6": 8, "5.0": 8}),
])
def test_percent_brackets_and_edges(slug, cases):
    _, r = ranges_of(slug, False)
    assert rp.is_partition(r)
    for v, i in cases.items():
        assert rp.winner_index(r, D(v)) == i, (slug, v)


def test_count_range_forms():
    assert bls.parse_count_range("Will the US add less than 25k jobs in November?", True) == (-bls.INF, D(24))
    assert bls.parse_count_range("Will JOLTS Job Openings be at least 7.8M in October?", True) == (D(7800), bls.INF)
    assert bls.parse_count_range("Will the US add 200k or more jobs?", True) == (D(200), bls.INF)
    assert bls.parse_count_range("Will the US add more than 200k jobs?", True) == (D(201), bls.INF)
    assert bls.parse_count_range("Will the US add between 25k and 50k jobs?", True) == (D(25), D(49))
    assert bls.parse_count_range("Will the US add between 25k and 50k jobs?", False) == (D(25), D(50))
    assert bls.parse_count_range("Will JOLTS be between 7.25M and 7.3M?", True) == (D(7250), D(7299))
    assert bls.parse_count_range("Will the US add 0.5k jobs?", True) is None
    assert bls.parse_count_range("Will the US lose jobs?", True) is None


# ---- order size and fetch rules -----------------------------------------------------------------------------------
def test_order_size():
    s = bls.order_size(0.62, cap=0.95, slip=0.02, tick=0.01, min_shares=5, rate=0.05)
    assert s == dict(limit=0.64, amount=3.2, worst=3.26, shares_at_limit=5.0)
    s = bls.order_size(0.94, cap=0.95, slip=0.02, tick=0.01, min_shares=5, rate=0.05)
    assert s["limit"] == 0.95 and s["amount"] == 4.75 and s["worst"] == 4.77
    s = bls.order_size(0.10, cap=0.95, slip=0.02, tick=0.01, min_shares=5, rate=0.05)
    assert s["limit"] == 0.12 and s["amount"] == 1.0 and s["shares_at_limit"] >= 5      # the 1 USD minimum
    s = bls.order_size(0.637, cap=0.95, slip=0.02, tick=0.001, min_shares=5, rate=0.05)
    assert s["limit"] == 0.657 and s["amount"] == 3.29 and s["shares_at_limit"] >= 5
    assert bls.net_edge(0.5, 0.05) == pytest.approx(0.4875) and bls.ceil_cent(1.001) == 1.01 and bls.ceil_cent(3.2) == 3.2


def test_bls_rate_floors_and_contact(monkeypatch):
    monkeypatch.delenv("BLS_CONTACT", raising=False)
    assert bls.user_agent() is None and bls.user_agent("ops@x.org").endswith("(contact: ops@x.org)")
    p = bls.Page("https://www.bls.gov/news.release/cpi.nr0.htm", None, min_gap=0.1)
    assert p.min_gap == bls.MIN_PATH_GAP_S and p.gate.gap == bls.MIN_HOST_GAP_S
    assert p.get()["status"] == "no_contact"                                      # no request without a contact
    assert bls.HostGate(0.1).gap == bls.MIN_HOST_GAP_S
    assert bls.is_bls("api.bls.gov") and not bls.is_bls("bls.gov.example.com") and not bls.is_bls("gamma-api.polymarket.com")


def test_file_pages_for_dry_runs(tmp_path):
    f = tmp_path / "jolts.htm.gz"
    p = bls.Page(f.as_uri(), None)
    assert p.get()["status"] == 404                                               # before the release
    f.write_bytes((FIX / "jolts_11032026.htm.gz").read_bytes())
    res = p.get()
    assert res["status"] == 200 and bls.parse_jolts(bls.decode_body(res["body"]), "September", 2026)["values"]
    assert os.path.getsize(f) > 0


def test_a_refusal_stops_the_host_and_a_503_waits(monkeypatch):
    gate = bls.HostGate()
    p = bls.Page("https://www.bls.gov/news.release/jolts.htm", "ua", gate=gate)
    q = bls.Page("https://www.bls.gov/news.release/jolts.nr0.htm", "ua", gate=gate)
    assert "Cache-Control" not in p.headers and "Pragma" not in p.headers
    assert bls.UA_NAME == "release-timing-recorder/1.0" and "polymarket" not in bls.user_agent("a@b.c").lower()
    sent = []
    monkeypatch.setattr(bls.Page, "_once", lambda self: sent.append(self.url) or dict(
        status=403, body=b"", headers={}, send=0, ttfb=0, recv=0, reused=False))
    assert p.get()["status"] == 403
    assert p.get()["status"] == "blocked" and q.get()["status"] == "blocked" and len(sent) == 1   # the host stops
    r = bls.Page("https://www.bls.gov/x.htm", "ua", gate=bls.HostGate())
    monkeypatch.setattr(bls.Page, "_once", lambda self: sent.append(self.url) or dict(
        status=503, body=b"", headers={"retry-after": "7"}, send=0, ttfb=0, recv=0, reused=False))
    assert r.get()["status"] == 503 and r.get()["status"] == "backoff" and len(sent) == 2
    assert 6 < r.retry_at - __import__("time").monotonic() <= 7
    assert bls.retry_after_s(None) == 5 and bls.retry_after_s("0") == 1 and bls.retry_after_s("9999") == 60
    assert bls.retry_after_s("not a date") == 5


def test_claims_check_the_process_start_time(tmp_path, monkeypatch):
    f = tmp_path / "c.json"
    f.write_text(json.dumps(dict(pid=os.getpid(), start=bls.proc_start(os.getpid()))))
    assert bls.read_claim(f) is not None
    monkeypatch.setattr(bls, "proc_start", lambda pid: "2")
    f.write_text(json.dumps(dict(pid=os.getpid(), start="1")))
    assert bls.read_claim(f) is None                                              # the pid runs another process
    f.write_text(json.dumps(dict(pid=2 ** 22 + 12345)))
    assert bls.read_claim(f) is None and bls.read_claim(tmp_path / "none.json") is None


def test_recorder_poll_plan():
    import bls_recorder as br
    T = 1000.0
    # primary: each 10 s before, aligned to its 0.5 s slot at T - 5, then each 1 s, then each 5 s after T + 30
    assert br.next_poll(T - 60, T - 60, T, True, 0) == T - 50
    assert br.next_poll(T - 9, T - 9, T, True, 1) == T - 4.5
    assert br.next_poll(T - 2, T - 2.5, T, True, 1) == T - 1.5
    assert br.next_poll(T + 31, T + 30.5, T, True, 0) == T + 35.5
    # secondary: nothing from T - 5 to T + 10, then each 4 s
    assert br.next_poll(T - 9, T - 9, T, False, 2) == T + 11
    assert br.next_poll(T - 3, T - 3, T, False, 3) == T + 11.5
    assert br.next_poll(T + 11, T + 11, T, False, 2) == T + 15
    # at most 2 requests per second from the primaries in the hot window
    sends = []
    for slot in (0, 1):
        t = T - 5 + 0.5 * slot
        while t < T + 30:
            sends.append(t)
            t = br.next_poll(t, t, T, True, slot)
    sends.sort()
    assert min(b - a for a, b in zip(sends, sends[1:])) >= 0.5 - 1e-9


def test_recorder_records_releases_at_the_same_second(tmp_path, monkeypatch):
    import argparse
    import asyncio
    import bls_recorder as br
    monkeypatch.delenv("BLS_CONTACT", raising=False)
    monkeypatch.setattr(br, "END_S", 1)
    page = tmp_path / "p.htm"
    page.write_text("<html>nothing</html>")
    rel = lambda code: dict(time="2030-01-01T13:30:00Z", code=code, month="October", year=2026, title="X",   # noqa: E731
                            paths={"archive": page.as_uri()}, events={})
    (tmp_path / "r.json").write_text(json.dumps({"a-1": rel("a"), "b-1": rel("b")}))
    args = argparse.Namespace(root=str(tmp_path / "out"), releases=str(tmp_path / "r.json"), claims="", only=["a-1", "b-1"],
                              now_offset_s=0.3, path=None, month="", no_api=True)
    rec = br.Recorder(args)
    assert asyncio.run(asyncio.wait_for(rec.main(), 20)) == 0
    logs = sorted(p.name.split("_")[1] for p in (tmp_path / "out").rglob("bls_*.jsonl.gz"))
    assert logs == ["a-1", "b-1"]
