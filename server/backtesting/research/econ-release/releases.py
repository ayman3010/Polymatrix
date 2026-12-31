"""Step 2: the release table. One row per (family, release) with the scheduled release second from the Gamma text.

Family = a keyword rule on the event slug (FAMILIES). Release second = the first "<Month> <day>, <year>, at <h:mm> AM/PM ET"
(or "<h:mm> AM/PM ET on <Month> <day>") in the market description; FOMC: the statement at 14:00 ET on the last meeting day;
central banks without a time in the text are kept with release=None (no window, not used).
Only binary markets with a 0/1 outcome. No P&L here.
Output: OUT/releases.parquet (one row per release) and OUT/markets.parquet (one row per market).
"""
import gzip
import json
import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pandas as pd

OUT = "./data/research/econ-release"
ET = ZoneInfo("America/New_York")
FAMILIES = [  # (family, slug regex); first match wins
    ("core_cpi", r"core-cpi"),
    ("cpi_us", r"inflation-us-(monthly|annual)|^cpi-"),
    ("cpi_china", r"inflation-china"),
    ("cpi_argentina", r"inflation-argentina|argentina-monthly-inflation"),
    ("nfp", r"jobs-added|how-many-jobs"),
    ("unemployment_us", r"^(?!.*(japan|brazil|uk|euro|canada|mexico|china|germany|korea)).*unemployment-rate"),
    ("jobless_claims", r"jobless|initial-claims"),
    ("pce", r"pce"),
    ("ppi", r"ppi"),
    ("gdp_us", r"^us-gdp|negative-gdp-growth-in-q"),
    ("ism", r"ism-"),
    ("umich", r"michigan"),
    ("jolts", r"jolts"),
    ("retail_sales", r"retail-sales"),
    ("fomc", r"^fed-decision-in|^fed-interest-rates"),
    ("ecb", r"^ecb-interest-rates"),
    ("boe", r"bank-of-england-decision"),
    ("boj", r"bank-of-japan-decision"),
    ("boc", r"bank-of-canada-decision|bank-of-canada-interest"),
    ("gdp_other", r"(china|japan|uk|euro|eurozone|germany|mexico|brazil|south-korea)-gdp|gdp-growth"),
]
MON = "January|February|March|April|May|June|July|August|September|October|November|December"
P1 = re.compile(rf"({MON})\s+(\d{{1,2}}),?\s+(\d{{4}}),?\s+(?:at\s+)?(\d{{1,2}})(?::(\d{{2}}))?\s*(AM|PM|a\.m\.|p\.m\.)\s*(ET|EST|EDT)", re.I)
P2 = re.compile(rf"(\d{{1,2}})(?::(\d{{2}}))?\s*(AM|PM|a\.m\.|p\.m\.)\s*(ET|EST|EDT)\s+on\s+({MON})\s+(\d{{1,2}}),?\s+(\d{{4}})", re.I)
P4 = re.compile(rf"scheduled for ({MON})\s+(\d{{1,2}}),?\s+(\d{{4}})", re.I)
P3 = re.compile(rf"meeting scheduled for ({MON})\s+(\d{{1,2}})(?:\s*-\s*(?:({MON})\s+)?(\d{{1,2}}))?,\s+(\d{{4}})", re.I)


def mk(mon, d, y, h, mi, ap):
    h = int(h) % 12 + (12 if ap.lower().startswith("p") else 0)
    t = datetime.strptime(f"{mon} {d} {y}", "%B %d %Y").replace(hour=h, minute=int(mi or 0), tzinfo=ET)
    return t.astimezone(ZoneInfo("UTC"))


def release_time(fam, desc):
    m = P1.search(desc)
    if m:
        return mk(m[1], m[2], m[3], m[4], m[5], m[6])
    m = P2.search(desc)
    if m:
        return mk(m[5], m[6], m[7], m[1], m[2], m[3])
    if fam in ("gdp_us",):  # BEA releases at 08:30 ET
        m = P4.search(desc)
        if m:
            return mk(m[1], m[2], m[3], 8, 30, "AM")
    if fam == "jobless_claims":  # DOL: Thursday 08:30 ET after the week ending (Saturday) in the title
        m = re.search(rf"week ending ({MON})\s+(\d{{1,2}}),?\s+(\d{{4}})", desc, re.I)
        if m:
            sat = datetime.strptime(f"{m[1]} {m[2]} {m[3]}", "%B %d %Y")
            th = sat + timedelta(days=5)
            return mk(th.strftime("%B"), th.day, th.year, 8, 30, "AM")
    if fam == "fomc":
        m = P3.search(desc)
        if m:
            mon = m[3] or m[1]
            day = m[4] or m[2]
            return mk(mon, day, m[5], 2, 0, "PM")
    return None


def family(slug):
    for f, rx in FAMILIES:
        if re.search(rx, slug):
            return f
    return None


def main():
    rows = []
    for line in gzip.open(f"{OUT}/events.jsonl.gz", "rt"):
        e = json.loads(line)
        fam = family(e["slug"])
        if not fam:
            continue
        for m in e.get("markets") or []:
            try:
                px = [float(x) for x in json.loads(m.get("outcomePrices") or "[]")]
                tok = json.loads(m.get("clobTokenIds") or "[]")
            except ValueError:
                continue
            if len(px) != 2 or sorted(px) != [0.0, 1.0] or not m.get("conditionId"):
                continue
            fs = m.get("feeSchedule") or {}
            rel = release_time(fam, m.get("description") or "")
            rows.append(dict(family=fam, event=e["slug"], cid=m["conditionId"], q=m.get("question"),
                             win=px.index(1.0), tok0=tok[0] if tok else None, tok1=tok[1] if len(tok) > 1 else None,
                             vol=float(m.get("volumeNum") or 0), neg=bool(m.get("negRisk")),
                             fee=float(fs.get("rate") or 0) if m.get("feesEnabled") else 0.0,
                             rebate=float(fs.get("rebateRate") or 0) if m.get("feesEnabled") else 0.0,
                             itode=m.get("itode"), source=m.get("resolutionSource") or "",
                             closed_time=m.get("closedTime"), release=rel))
    mk_ = pd.DataFrame(rows)
    # One release per event: the most common parsed time in the event.
    rel = mk_.dropna(subset=["release"]).groupby("event")["release"].agg(lambda s: s.mode().iloc[0])
    mk_["release"] = mk_["event"].map(rel)
    mk_.to_parquet(f"{OUT}/markets.parquet")
    r = mk_.groupby(["family", "event"]).agg(release=("release", "first"), markets=("cid", "size"), vol=("vol", "sum"),
                                              fee=("fee", "max"), itode=("itode", lambda s: s.notna().sum()),
                                              source=("source", "first")).reset_index()
    r.to_parquet(f"{OUT}/releases.parquet")
    pd.set_option("display.width", 250)
    s = r.groupby("family").agg(events=("event", "size"), with_time=("release", lambda s: s.notna().sum()),
                                markets=("markets", "sum"), vol_k=("vol", lambda v: round(v.sum() / 1e3)),
                                fee=("fee", "max"), itode=("itode", "sum"),
                                first=("release", "min"), last=("release", "max"))
    print(s.sort_values("vol_k", ascending=False).to_string())
    r.loc[r.release.notna(), "hhmm"] = r.release.dt.tz_convert(ET).dt.strftime("%H:%M")
    print(r.groupby(["family", "hhmm"]).size().to_string())


if __name__ == "__main__":
    main()
