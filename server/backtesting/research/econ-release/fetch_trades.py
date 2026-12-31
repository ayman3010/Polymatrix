"""Step 3: public taker prints around each valid release second (data-api /v2/trades, taker_only=true).

Valid release: T at 08:30, 10:00 or 14:00 ET, and the market closedTime on the same ET date as T.
The data-api gives the newest prints first with a cursor; we page back until the oldest print is before T - PRE.
A market is flagged `cut` if MAX_PAGES is reached before T - PRE.
Output: OUT/trades.parquet (one row per taker print in [T - PRE, T + POST]) and OUT/valid_markets.parquet.
Run: python fetch_trades.py
"""
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from zoneinfo import ZoneInfo

import pandas as pd

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "arb-scan"))
from common import DAPI, get  # noqa: E402

OUT = "./data/research/econ-release"
ET = ZoneInfo("America/New_York")
PRE, POST = 900, 900
MAX_PAGES = 200
MIN_VOL = 50.0


def valid(m):
    m = m.dropna(subset=["release"]).copy()
    m["T"] = m.release.dt.tz_convert(ET)
    m = m[m["T"].dt.strftime("%H:%M").isin(["08:30", "10:00", "14:00"])]
    ct = pd.to_datetime(m.closed_time, utc=True, format="mixed").dt.tz_convert(ET)
    m = m[ct.dt.date == m["T"].dt.date]
    m = m[m.vol >= MIN_VOL]
    m["t0"] = m.release.astype("int64") // 10**9 if m.release.dtype != object else 0
    m["t0"] = [int(x.timestamp()) for x in m.release]
    return m


def pull(row):
    out, cur, cut = [], None, True
    lo, hi = row.t0 - PRE, row.t0 + POST
    for _ in range(MAX_PAGES):
        p = dict(condition=row.cid, limit=1000, taker_only="true")
        if cur:
            p["cursor"] = cur
        d = get(f"{DAPI}/trades", p)
        if not isinstance(d, dict):
            break
        data = d.get("data") or []
        for r in data:
            ts = int(r["timestamp"])
            if lo <= ts <= hi:
                out.append(dict(cid=row.cid, ts=ts, buy=r["side"] == "BUY", oi=int(r["outcome_index"]),
                                size=float(r["size"]), price=float(r["price"]), wallet=r["proxy_wallet"],
                                name=r.get("name") or r.get("pseudonym") or "", tx=r["transaction_hash"]))
        cur = (d.get("pagination") or {}).get("next_cursor")
        if not data or min(int(r["timestamp"]) for r in data) < lo or not cur:
            cut = False
            break
    return out, cut


def main():
    m = valid(pd.read_parquet(f"{OUT}/markets.parquet"))
    print("valid markets", len(m), "events", m.event.nunique(), "clusters", m.t0.nunique(), flush=True)
    rows, cuts = [], []
    with ThreadPoolExecutor(4) as ex:
        for (i, r), (t, cut) in zip(m.iterrows(), ex.map(pull, [r for _, r in m.iterrows()])):
            rows += t
            cuts.append(cut)
    m["cut"] = cuts
    m.drop(columns=["T"]).to_parquet(f"{OUT}/valid_markets.parquet")
    pd.DataFrame(rows).to_parquet(f"{OUT}/trades.parquet")
    print("prints", len(rows), "cut markets", sum(cuts), flush=True)


if __name__ == "__main__":
    main()
