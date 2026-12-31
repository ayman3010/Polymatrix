"""Step 4: the frozen L1 test of docs/research/strategy-lab/mechanism_econ_release.md (rule frozen in d6401f90).

Input: OUT/trades.parquet, OUT/valid_markets.parquet. Output: OUT/clusters.csv, OUT/cells.csv, OUT/report.json; tables on stdout.
"""
import json
import math
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

OUT = "./data/research/econ-release"
ET = ZoneInfo("America/New_York")
XS = [0, 2, 4, 6, 10]
M = 0.01
W = 600
SPLIT = pd.Timestamp("2026-06-01", tz="UTC").timestamp()
SEEN = {int(pd.Timestamp(x, tz="UTC").timestamp()) for x in ["2026-11-06 13:30", "2026-11-10 13:30"]}
HS = [1, 5, 30, 60]


def norm_p(t):
    return math.erfc(abs(t) / math.sqrt(2))


def tstat(v):
    v = np.asarray(v, float)
    if len(v) < 2 or v.std(ddof=1) == 0:
        return float("nan")
    return v.mean() / (v.std(ddof=1) / math.sqrt(len(v)))


def load():
    m = pd.read_parquet(f"{OUT}/valid_markets.parquet")
    t = pd.read_parquet(f"{OUT}/trades.parquet").merge(m[["cid", "family", "event", "win", "fee", "t0", "cut"]], on="cid")
    t["dt"] = t.ts - t.t0
    p, f = t.price, t.fee
    feeps = f * p * (1 - p)
    t["inf"] = (t.buy & (t.oi == t.win)) | (~t.buy & (t.oi != t.win))
    t["ps"] = np.where(t.buy, 1 - p - feeps, p - feeps)  # profit per share for the informed side
    t["profit"] = np.where(t.inf & (t.ps >= M), t.ps * t["size"], 0.0)
    t["usd"] = np.where(t.buy, p, 1 - p) * t["size"]  # USD at risk for the informed side
    return m, t


def markouts(t):
    """Per informed print after T: token-price markout from later prints of the same token (VWAP in [ts+h-1, ts+h+1])."""
    out = {h: [] for h in HS}
    tok = t.assign(tp=t.price).groupby(["cid", "oi"])
    for (cid, oi), g in tok:
        g = g.sort_values("ts")
        ts, tp, sz = g.ts.values, g.tp.values, g["size"].values
        sel = g[(g.profit > 0) & (g.dt >= 0)]
        for _, r in sel.iterrows():
            for h in HS:
                k = (ts >= r.ts + h - 1) & (ts <= r.ts + h + 1)
                if k.sum() == 0:
                    continue
                v = (tp[k] * sz[k]).sum() / sz[k].sum()
                mk = (v - r.price) if r.buy else (r.price - v)
                out[h].append((mk, r["size"]))
    res = {}
    for h, v in out.items():
        if v:
            a = np.array(v)
            res[f"{h}s"] = dict(n=len(a), cents_per_share=round(100 * (a[:, 0] * a[:, 1]).sum() / a[:, 1].sum(), 2))
    return res


def main():
    m, t = load()
    cl = m.groupby("t0").agg(families=("family", lambda s: "+".join(sorted(set(s)))), markets=("cid", "size"),
                             vol=("vol", "sum"), cut=("cut", "sum")).reset_index()
    cl["T_et"] = [pd.Timestamp(x, unit="s", tz="UTC").tz_convert(ET).strftime("%Y-%m-%d %H:%M") for x in cl.t0]
    cl["split"] = np.where(cl.t0.isin(SEEN), "seen", np.where(cl.t0 < SPLIT, "discovery", "holdout"))
    for x in XS:
        s = t[(t.dt >= x) & (t.dt <= W)].groupby("t0").profit.sum()
        cl[f"P{x}"] = cl.t0.map(s).fillna(0.0)
    # Placebo: same side, [T-600, T)
    pre = t[(t.dt >= -W) & (t.dt < 0)].groupby("t0").profit.sum()
    cl["placebo"] = cl.t0.map(pre).fillna(0.0)
    inf5 = t[(t.inf) & (t.ps >= 0.05) & (t.dt >= -W)].groupby("t0").dt.min()
    cl["first5c_dt"] = cl.t0.map(inf5)
    # Survival: time at which 50% and 90% of the [0, 600] profit is reached; last print with >= 3c per share
    post = t[(t.dt >= 0) & (t.dt <= W) & (t.profit > 0)].sort_values("dt")
    q50, q90, last3 = {}, {}, {}
    for c, g in post.groupby("t0"):
        cs = g.profit.cumsum() / g.profit.sum()
        q50[c] = g.dt.values[np.searchsorted(cs.values, 0.5)]
        q90[c] = g.dt.values[np.searchsorted(cs.values, 0.9)]
        k = g[g.ps >= 0.03]
        last3[c] = k.dt.max() if len(k) else np.nan
    cl["t50"], cl["t90"], cl["last3c"] = cl.t0.map(q50), cl.t0.map(q90), cl.t0.map(last3)
    cl.to_csv(f"{OUT}/clusters.csv", index=False)

    # Cells: pooled + each family (family clusters = family x t0)
    fam = t[(t.dt <= W)].copy()
    cells = []
    groups = [("pooled", cl)]
    for f, g in m.groupby("family"):
        fc = g.groupby("t0").size().rename("n").reset_index()
        fc["split"] = np.where(fc.t0.isin(SEEN), "seen", np.where(fc.t0 < SPLIT, "discovery", "holdout"))
        for x in XS:
            s = fam[(fam.family == f) & (fam.dt >= x)].groupby("t0").profit.sum()
            fc[f"P{x}"] = fc.t0.map(s).fillna(0.0)
        groups.append((f, fc))
    for name, g in groups:
        for sp in ["discovery", "holdout", "seen"]:
            gg = g[g.split == sp]
            for x in XS:
                v = gg[f"P{x}"].values
                tt = tstat(v)
                cells.append(dict(cell=name, split=sp, X=x, n=len(v), mean=round(v.mean(), 1) if len(v) else np.nan,
                                  median=round(float(np.median(v)), 1) if len(v) else np.nan,
                                  total=round(v.sum(), 0), t=round(tt, 2), share_pos=round((v > 0).mean(), 2) if len(v) else np.nan))
    cells = pd.DataFrame(cells)
    nc = ((cells.n >= 5) & (cells.split == "holdout")).sum()
    cells["p_bonf"] = [min(1.0, norm_p(r.t) / 2 * nc) if r.n >= 5 and not math.isnan(r.t) else np.nan for r in cells.itertuples()]
    cells.to_csv(f"{OUT}/cells.csv", index=False)

    # Rivals after T
    rv = t[(t.dt >= 0) & (t.dt <= W)].groupby(["wallet", "name"]).profit.sum().sort_values(ascending=False)
    top = rv.head(8)

    pd.set_option("display.width", 250)
    pd.set_option("display.max_rows", 300)
    print(cl[["T_et", "split", "families", "markets", "cut", "P0", "P2", "P4", "P6", "P10", "placebo", "first5c_dt", "t50", "t90", "last3c"]].to_string())
    print(cells[cells.cell == "pooled"].to_string())
    print(cells[(cells.cell != "pooled") & (cells.X == 2)].to_string())
    print("Bonferroni cells (holdout, n>=5):", nc)
    print("top rivals", (top / rv[rv > 0].sum()).round(3).to_string())
    ho = cl[cl.split == "holdout"]
    days = (ho.t0.max() - ho.t0.min()) / 86400 if len(ho) else float("nan")
    mko = markouts(t[(t.dt >= -W) & (t.dt <= W + 70)])
    rep = dict(rule_commit="d6401f90", clusters=cl.split.value_counts().to_dict(), bonferroni_cells=int(nc),
               holdout_days=round(days, 1), markouts=mko,
               gate2_ratio_holdout=round(ho.P2.sum() / ho.P0.sum(), 3) if ho.P0.sum() else None,
               placebo_per_min_holdout=round(ho.placebo.sum() / 10 / len(ho), 2) if len(ho) else None,
               post_per_min_holdout=round(ho.P2.sum() / ((W - 2) / 60) / len(ho), 2) if len(ho) else None,
               first5c_at_or_after_T=round((ho.first5c_dt >= 0).mean(), 3) if len(ho) else None,
               first5c_dt_median=float(ho.first5c_dt.median()) if len(ho) else None,
               t50_median=float(ho.t50.median()), t90_median=float(ho.t90.median()),
               top_rivals={f"{n or w[:10]}": round(v / rv[rv > 0].sum(), 3) for (w, n), v in top.items()})
    json.dump(rep, open(f"{OUT}/report.json", "w"), indent=1, default=str)
    print(json.dumps(rep, indent=1, default=str))


if __name__ == "__main__":
    main()
