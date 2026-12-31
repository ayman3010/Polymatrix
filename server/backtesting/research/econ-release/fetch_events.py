"""Step 1: closed Gamma events of the economics tags that end between START and now.

Read-only, public Gamma only. Output: OUT/events.jsonl.gz (raw Gamma events, one per line, deduplicated by id).
Run: python fetch_events.py [--start 2025-06-01]
"""
import argparse
import gzip
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "arb-scan"))
from common import GAMMA, get  # noqa: E402

OUT = "./data/research/econ-release"
TAGS = ["economy", "economics", "fed", "fomc", "fed-rates", "inflation", "macro-indicators", "cpi", "jobs",
        "jobs-report", "unemployment", "gdp", "economic-policy", "macro"]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default="2025-06-01")
    a = ap.parse_args()
    os.makedirs(OUT, exist_ok=True)
    seen = {}
    for tag in TAGS:
        off = 0
        while True:
            d = get(f"{GAMMA}/events", dict(tag_slug=tag, closed="true", limit=100, offset=off,
                                             end_date_min=a.start + "T00:00:00Z", order="endDate", ascending="false"))
            if not isinstance(d, list) or not d:
                break
            for e in d:
                seen[e["id"]] = e
            off += len(d)
            if len(d) < 100:
                break
        print(tag, off, "total", len(seen), flush=True)
    with gzip.open(f"{OUT}/events.jsonl.gz", "wt") as f:
        for e in seen.values():
            f.write(json.dumps(e) + "\n")


if __name__ == "__main__":
    main()
