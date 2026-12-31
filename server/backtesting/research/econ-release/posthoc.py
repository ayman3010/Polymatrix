"""Step 5 (post hoc, NOT the frozen gate): diagnostics chosen after the frozen read of analyze.py.

1. Profit by block-time second after T (holdout). 2. Same-length contrast: profit in [T+2, T+60] minus profit in [T-58, T)
   per cluster, all and without FOMC. 3. Stake (USD at risk) and return per USD of the informed prints after T.
4. Capacity per day without FOMC. Output: OUT/posthoc.json and stdout.
"""
import json
import math

import numpy as np
import pandas as pd

from analyze import OUT, SEEN, SPLIT, load, tstat

DTS = [0, 2, 4, 6, 8, 10, 12, 15, 20, 30, 60, 120, 600]


def main():
    m, t = load()
    t["split"] = np.where(t.t0.isin(SEEN), "seen", np.where(t.t0 < SPLIT, "discovery", "holdout"))
    t["fomc"] = t.family == "fomc"
    rep = {}
    ho = t[(t.split == "holdout") & (t.dt >= 0) & (t.dt <= 600) & (t.profit > 0)]
    bins = pd.cut(ho.dt, [-1] + DTS[1:], right=False)
    rep["profit_by_dt_holdout"] = ho.groupby([ho.fomc, bins], observed=True).profit.sum().round(0).astype(int).to_dict()
    rep["profit_by_dt_holdout"] = {f"{'fomc' if k[0] else 'non_fomc'} {k[1]}": v for k, v in rep["profit_by_dt_holdout"].items()}
    rep["dt_values_seen"] = sorted(t[(t.dt >= 0) & (t.dt <= 12)].dt.unique().tolist())
    cl = m.groupby("t0").agg(fomc=("family", lambda s: (s == "fomc").all())).reset_index()
    cl["split"] = np.where(cl.t0.isin(SEEN), "seen", np.where(cl.t0 < SPLIT, "discovery", "holdout"))
    post = t[(t.dt >= 2) & (t.dt <= 60)].groupby("t0").profit.sum()
    pre = t[(t.dt >= -58) & (t.dt < 0)].groupby("t0").profit.sum()
    stake = t[(t.dt >= 2) & (t.dt <= 600) & (t.profit > 0)].groupby("t0").usd.sum()
    p600 = t[(t.dt >= 2) & (t.dt <= 600)].groupby("t0").profit.sum()
    cl["post60"], cl["pre58"] = cl.t0.map(post).fillna(0), cl.t0.map(pre).fillna(0)
    cl["excess"] = cl.post60 - cl.pre58
    cl["stake"], cl["P2"] = cl.t0.map(stake).fillna(0), cl.t0.map(p600).fillna(0)
    out = {}
    for sp in ["discovery", "holdout"]:
        for name, g in [("all", cl[cl.split == sp]), ("non_fomc", cl[(cl.split == sp) & ~cl.fomc])]:
            v = g.excess.values
            tt = tstat(v)
            out[f"{sp} {name}"] = dict(n=len(v), excess_mean=round(v.mean(), 1), excess_median=round(float(np.median(v)), 1),
                                       t=round(tt, 2), p_two_sided=round(math.erfc(abs(tt) / math.sqrt(2)), 4),
                                       logP2_mean=round(float(np.log1p(g.P2).mean()), 2),
                                       P2_mean=round(g.P2.mean(), 1), P2_median=round(g.P2.median(), 1),
                                       stake_total=round(g.stake.sum(), 0), profit_total=round(g.P2.sum(), 0),
                                       return_per_usd=round(g.P2.sum() / g.stake.sum(), 3) if g.stake.sum() else None)
    rep["contrast"] = out
    h = cl[(cl.split == "holdout") & ~cl.fomc]
    days = 164.0
    rep["capacity_non_fomc_holdout"] = dict(clusters=len(h), days=days, first_taker_usd_per_day=round(h.P2.sum() / days, 1),
                                            stake_usd_per_cluster_median=round(h.stake.median(), 0),
                                            at_10pct=round(0.10 * h.P2.sum() / days, 1), at_25pct=round(0.25 * h.P2.sum() / days, 1))
    # Price of the informed prints after T (where the profit sits)
    pb = pd.cut(np.where(ho.buy, ho.price, 1 - ho.price), [0, 0.5, 0.8, 0.9, 0.95, 0.98, 1.0])
    rep["profit_by_informed_price_holdout"] = {str(k): int(v) for k, v in ho.groupby(pb, observed=True).profit.sum().round(0).items()}
    # Wallet concentration without FOMC, holdout
    hw = ho[~ho.fomc].groupby("name").profit.sum().sort_values(ascending=False)
    rep["top_wallets_non_fomc_holdout"] = (hw.head(6) / hw.sum()).round(3).to_dict()
    rep["n_wallets_non_fomc_holdout"] = int((hw > 0).sum())
    json.dump(rep, open(f"{OUT}/posthoc.json", "w"), indent=1, default=str)
    print(json.dumps(rep, indent=1, default=str))


if __name__ == "__main__":
    main()
