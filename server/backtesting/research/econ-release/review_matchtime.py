"""Review (2026-11-13): independent recompute of the headline and a match-time version of it.

Winner and fee come again from the raw Gamma events (events.jsonl.gz), not from releases.py. Prints: trades.parquet (data-api).
Data-api print times are Polygon block times (onchain_check.py). The CLOB match is about 2 to 3 s before the block time
(noon-endgame: block - 2.67 s; trader-dsp: block - 2.2 s), so "after T + X" in block time is not "matched after T + X".
LAG = 0 repeats the study; LAG = 2 and 3 move every print to its match time. Read-only, prints only.
"""
import gzip
import json
import math

import numpy as np
import pandas as pd

D = "./data/research/econ-release"
SPLIT = pd.Timestamp("2026-06-01", tz="UTC").timestamp()
SEEN = {int(pd.Timestamp(x, tz="UTC").timestamp()) for x in ["2026-11-06 13:30", "2026-11-10 13:30"]}


def tt(v):
    v = np.asarray(v, float)
    return v.mean() / (v.std(ddof=1) / math.sqrt(len(v)))


def main():
    win, fee = {}, {}
    for line in gzip.open(f"{D}/events.jsonl.gz", "rt"):
        for mk in json.loads(line).get("markets") or []:
            try:
                px = [float(x) for x in json.loads(mk.get("outcomePrices") or "[]")]
            except ValueError:
                continue
            if len(px) == 2 and sorted(px) == [0.0, 1.0]:
                win[mk["conditionId"]] = px.index(1.0)
                fs = mk.get("feeSchedule") or {}
                fee[mk["conditionId"]] = float(fs.get("rate") or 0) if mk.get("feesEnabled") else 0.0
    vm = pd.read_parquet(f"{D}/valid_markets.parquet")[["cid", "t0", "family"]]
    t = pd.read_parquet(f"{D}/trades.parquet").merge(vm, on="cid")
    t["w"], t["f"] = t.cid.map(win), t.cid.map(fee)
    p = t.price
    inf = np.where(t.buy, t.oi == t.w, t.oi != t.w)
    ps = np.where(t.buy, 1 - p, p) - t.f * p * (1 - p)
    t["pr"] = np.where(inf & (ps >= 0.01), ps * t["size"], 0.0)
    t["dt"] = t.ts - t.t0
    cl = vm.groupby("t0").agg(fomc=("family", lambda s: (s == "fomc").all())).reset_index()
    ho = cl[(cl.t0 >= SPLIT) & ~cl.t0.isin(SEEN)]
    nf = ~ho.fomc.values
    for lag in [0, 2, 3]:
        for x in [0, 2, 4]:
            v = ho.t0.map(t[(t.dt - lag >= x) & (t.dt <= 600)].groupby("t0").pr.sum()).fillna(0)
            print(f"lag {lag} s, X {x} s: holdout n {len(v)} mean {v.mean():.0f} median {v.median():.0f} t {tt(v):.2f} "
                  f"p_bonf40 {min(1, 40 * math.erfc(tt(v) / math.sqrt(2)) / 2):.2f} total {v.sum():.0f} | without FOMC "
                  f"n {nf.sum()} mean {v[nf].mean():.0f} t {tt(v[nf]):.2f} USD/day {v[nf].sum() / 164:.0f}")
        post = t[(t.dt - lag >= 2) & (t.dt - lag <= 60)].groupby("t0").pr.sum()
        pre = t[(t.dt - lag >= -58) & (t.dt - lag < 0)].groupby("t0").pr.sum()
        ex = (ho.t0.map(post).fillna(0) - ho.t0.map(pre).fillna(0))[nf]
        print(f"lag {lag} s post-hoc contrast without FOMC: mean {ex.mean():.0f} t {tt(ex):.2f} "
              f"p_two_sided x40 {min(1, 40 * math.erfc(tt(ex) / math.sqrt(2))):.2f}")


if __name__ == "__main__":
    main()
