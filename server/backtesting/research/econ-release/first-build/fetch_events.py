"""Step 1: all closed Gamma events of the last N days with an economics tag (read-only).
Output: OUT/events.jsonl.gz (trimmed events with markets and full descriptions).
Run: python fetch_events.py [--days 92]
"""
import argparse, datetime as dt, gzip, json, os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "arb-scan"))
from common import GAMMA, get  # noqa: E402

OUT = "./data/research/econ-release/f14f6d"
TAGS = ["economy", "economics", "fed", "fomc", "macro-indicators", "inflation", "fed-rates", "economic-policy",
        "jobs-report", "cpi", "gdp", "unemployment", "interest-rates", "central-banks", "fed-interest-rates"]
MK = ["id", "slug", "question", "conditionId", "clobTokenIds", "outcomes", "outcomePrices", "volumeNum", "feesEnabled",
      "feeSchedule", "negRisk", "closed", "closedTime", "createdAt", "startDate", "endDate", "resolutionSource",
      "groupItemTitle", "description", "umaResolutionStatus", "orderMinSize", "orderPriceMinTickSize"]
EK = ["id", "slug", "title", "negRisk", "createdAt", "startDate", "endDate", "closed", "volume", "seriesSlug",
      "resolutionSource", "description"]

def trim(e):
    o = {k: e.get(k) for k in EK}
    o["tags"] = [t.get("slug") for t in e.get("tags") or []]
    o["series"] = [s.get("slug") for s in e.get("series") or []]
    o["markets"] = [{k: m.get(k) for k in MK} for m in e.get("markets") or []]
    return o

if __name__ == "__main__":
    ap = argparse.ArgumentParser(); ap.add_argument("--days", type=int, default=92); a = ap.parse_args()
    now = dt.datetime.now(dt.timezone.utc)
    lo = (now - dt.timedelta(days=a.days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    ev = {}
    for tag in TAGS:
        n = 0
        for off in range(0, 10000, 100):
            d = get(f"{GAMMA}/events", dict(closed="true", limit=100, offset=off, end_date_min=lo, tag_slug=tag))
            if not isinstance(d, list) or not d:
                break
            for e in d:
                ev[e["id"]] = trim(e)
            n += len(d)
            if len(d) < 100:
                break
        print(tag, n, len(ev), flush=True)
    with gzip.open(f"{OUT}/events.jsonl.gz", "wt") as f:
        for e in ev.values():
            f.write(json.dumps(e) + "\n")
    print("events", len(ev))
