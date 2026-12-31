"""Phases 3-4: feature sets, decision delay and model settings for the maker quote filter (walk-forward by day).

Rows: the maker labels (phase2_labels.py), one per quote-second and token. Features: the signal-strength recorder
grid taken `lag` ms before the post time (the decision is made on data that old), plus the label's own book and
activity columns at the post time. A Down-token row flips every directional feature. Target: the quote value
y = p_fill x 5 s markout (cents per share, rebate in). Walk-forward: train on all earlier days, test on the next
(Oct 27 to 31); training rows of a market that is also in the test day are dropped (purge). A quote is kept when the
forecast is above 0.

Experiments (--exp):
  lag    Phase 3: FULL features at lag 0, 100, 200, 300, 500 ms.
  sets   Phase 3: FULL, LIVE (what the live bot computes now) and LIVE + ACT (Polymarket activity) at --lag.
  tune   Phase 4: 12 LightGBM settings on --set at --lag; deflated Sharpe ratio over all trials.
Every run appends its rows to <out>/variants.jsonl (the variant log).

Run: server/.venv/bin/python server/backtesting/research/ml-maker-protect/phase4_models.py --exp lag
"""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
from statistics import NormalDist

import numpy as np
import pandas as pd
from lightgbm import LGBMRegressor
from sklearn.linear_model import Ridge
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

LABELS = Path("./data/research/ml-maker-protect/labels")
GRID = Path("./data/research/signal-strength/grid/recorder/btc")
OUT = Path("./data/research/ml-maker-protect/phase4")
N_PRIOR_TRIALS = 13 + 1 + 10       # stale-ask family 13, phase 1 LightGBM 1, phase 2 kill point 10

HORIZONS = ("0.25", "0.5", "1", "2", "5")
MOMS = [f"mom_{s}_{k}_{h}" for s in ("spot", "perp") for k in ("trade", "mid", "micro") for h in HORIZONS]
FAIRS = [f"fair_{s}_{k}" for s in ("spot", "perp") for k in ("trade", "mid", "micro")]
BOOKS = [f"{s}_{k}" for s in ("spot", "perp") for k in ("imb1", "imb5", "imb20", "imb5bp", "flow1", "flow5")]
PM_DIR = ["pm_imb", "pm_flow5", "delta_bp"]
OWN = ["bid", "spread_c", "queue", "tte_s"]
ACT = ["n_chg_500", "age_book_ms", "n_trades_5s", "sold_1s", "bought_1s", "q_chg_1s"]
ACT_DIR: list[str] = []            # sold/bought are already per our token

SETS = {
    "FULL": MOMS + ["gap_" + f[5:] for f in FAIRS] + BOOKS + PM_DIR + OWN,
    "LIVE": [f"mom_{s}_trade_{h}" for s in ("spot", "perp") for h in HORIZONS]
            + ["gap_spot_trade", "gap_perp_trade"] + PM_DIR + OWN,
}
SETS["LIVE_ACT"] = SETS["LIVE"] + ACT
SETS["FULL_ACT"] = SETS["FULL"] + ACT

BASE_LGBM = dict(n_estimators=300, learning_rate=0.05, num_leaves=15, max_depth=4, min_child_samples=500,
                 subsample=0.8, subsample_freq=1, colsample_bytree=0.8, reg_lambda=1.0, verbose=-1)


def load(labels: Path, lag_ms: int) -> pd.DataFrame:
    lab = pd.concat([pd.read_parquet(p) for p in sorted(labels.glob("[!.]*.parquet"))], ignore_index=True)
    cols = ["t", "mid", "valid"] + MOMS + FAIRS + BOOKS + PM_DIR
    lag = lag_ms * 1000
    parts = []
    for p in sorted(GRID.glob("[!.]*.parquet")):
        g = pd.read_parquet(p, columns=cols)
        g = g[(g["t"] + lag) % 1_000_000 == 0]
        g = g.astype({c: "float32" for c in cols if c not in ("t", "valid")})
        g["t"] = g["t"] + lag                              # the post time this (older) row serves
        parts.append(g)
    grid = pd.concat(parts, ignore_index=True)
    df = lab.merge(grid, left_on="t_us", right_on="t", how="inner")
    sign = np.where(df["side"] == "up", 1.0, -1.0).astype("float32")
    for f in FAIRS:
        df["gap_" + f[5:]] = (df[f] - df["mid"] * 100) * sign
    for c in MOMS + BOOKS + PM_DIR:
        df[c] = df[c] * sign
    df["y"] = df["p_fill"] * df["mk5"].fillna(0)
    df["spread_c"] = (df["ask"] - df["bid"]) * 100
    df["day"] = pd.to_datetime(df["t_us"], unit="us").dt.strftime("%Y-%m-%d")
    return df[df["valid"].astype(bool)].reset_index(drop=True)


def clustered(d: pd.DataFrame, col: str, weight: str | None = None) -> dict:
    if len(d) == 0:
        return {"n": 0, "mean_c": None, "t": None}
    w = d[weight].to_numpy() if weight else np.ones(len(d))
    x = d[col].fillna(0).to_numpy()
    if w.sum() <= 0:
        return {"n": 0, "mean_c": None, "t": None}
    m = float((w * x).sum() / w.sum())
    g = d.assign(u=w * (x - m)).groupby("slug")["u"].sum().to_numpy()
    se = math.sqrt((g ** 2).sum()) / w.sum()
    return {"n": round(float(w.sum()), 1), "mean_c": round(m, 3), "t": round(m / se, 2) if se > 0 else None}


def walk_forward(df: pd.DataFrame, features: list[str], make) -> np.ndarray:
    d = df.dropna(subset=features)
    pred = pd.Series(np.nan, index=df.index)
    days = sorted(d["day"].unique())
    for i, day in enumerate(days[2:], start=2):
        te = d["day"] == day
        test_slugs = set(d.loc[te, "slug"])
        tr = d["day"].isin(days[:i]) & ~d["slug"].isin(test_slugs)
        m = make().fit(d.loc[tr, features], d.loc[tr, "y"])
        pred.loc[d.index[te.to_numpy()]] = m.predict(d.loc[te, features])
    return pred.to_numpy()


def score(df: pd.DataFrame, pred: np.ndarray) -> dict:
    ok = ~np.isnan(pred)
    test = df[ok].assign(pred=pred[ok])
    keep = test[test["pred"] > 0]
    filled = keep[keep["p_fill"] > 0]
    per_market = keep.groupby("slug")["y"].sum().reindex(test["slug"].unique(), fill_value=0.0).to_numpy()
    days = test["day"].nunique()
    return {"test_quotes": len(test), "kept_share": round(len(keep) / max(1, len(test)), 4),
            "per_quote": clustered(keep, "y"), "per_fill_5s": clustered(filled, "mk5", "p_fill"),
            "per_fill_1s": clustered(filled, "mk1", "p_fill"), "per_fill_60s": clustered(filled, "mk60", "p_fill"),
            "per_fill_settle": clustered(filled, "mk_settle", "p_fill"),
            "fills_per_day": round(float(filled["p_fill"].sum()) / max(1, days), 1),
            "usd_per_day_5sh": round(float(keep["y"].sum()) * 5 / 100 / max(1, days), 2),
            "corr": round(float(np.corrcoef(test["pred"], test["y"])[0, 1]), 4),
            "by_day": {d: clustered(g, "y")["mean_c"] for d, g in keep.groupby("day")},
            "market_pnl": per_market}


def deflated_sharpe(srs: list[float], sr: float, pnl: np.ndarray, n_trials: int) -> float:
    """Bailey and Lopez de Prado: P(true Sharpe > 0) after picking the best of n_trials (per-market Sharpe)."""
    nd = NormalDist()
    var_sr = float(np.var(srs, ddof=1)) if len(srs) > 1 else 0.0
    g = 0.5772156649
    sr0 = math.sqrt(var_sr) * ((1 - g) * nd.inv_cdf(1 - 1 / n_trials) + g * nd.inv_cdf(1 - 1 / (n_trials * math.e)))
    T = len(pnl)
    x = (pnl - pnl.mean()) / (pnl.std() + 1e-12)
    skew, kurt = float((x ** 3).mean()), float((x ** 4).mean())
    den = math.sqrt(max(1e-12, 1 - skew * sr + (kurt - 1) / 4 * sr * sr))
    return nd.cdf((sr - sr0) * math.sqrt(T - 1) / den)


def log_variant(row: dict) -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    with open(OUT / "variants.jsonl", "a") as fh:
        fh.write(json.dumps(row, default=float) + "\n")


def show(name: str, r: dict) -> None:
    print(f"{name:<34} kept {r['kept_share']:.3f}  5s {r['per_fill_5s']['mean_c']} (t {r['per_fill_5s']['t']})"
          f"  60s {r['per_fill_60s']['mean_c']}  settle {r['per_fill_settle']['mean_c']}"
          f"  fills/day {r['fills_per_day']}  USD/day {r['usd_per_day_5sh']}  corr {r['corr']}", flush=True)


def run(df, features, make, name, meta) -> dict:
    r = score(df, walk_forward(df, features, make))
    show(name, r)
    pnl = r.pop("market_pnl")
    r["sharpe_market"] = float(pnl.mean() / (pnl.std() + 1e-12))
    log_variant({"name": name, **meta, **{k: v for k, v in r.items()}})
    r["market_pnl"] = pnl
    return r


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--exp", choices=("lag", "sets", "tune"), required=True)
    ap.add_argument("--labels", default=str(LABELS))
    ap.add_argument("--lag", type=int, default=100)
    ap.add_argument("--set", default="LIVE_ACT")
    a = ap.parse_args()
    labels = Path(a.labels)
    lgbm = lambda **kw: (lambda: LGBMRegressor(**{**BASE_LGBM, **kw}))
    ridge = lambda: make_pipeline(StandardScaler(), Ridge(alpha=10.0))
    results = {}
    if a.exp == "lag":
        for lag in (0, 100, 200, 300, 500):
            df = load(labels, lag)
            results[lag] = run(df, SETS["FULL"], lgbm(), f"FULL lgbm lag {lag}", {"exp": "lag", "lag": lag, "set": "FULL"})
            del df
    elif a.exp == "sets":
        df = load(labels, a.lag)
        for s in [x for x in ("FULL", "LIVE", "LIVE_ACT", "FULL_ACT") if all(c in df for c in SETS[x])]:
            results[s] = run(df, SETS[s], lgbm(), f"{s} lgbm lag {a.lag}", {"exp": "sets", "lag": a.lag, "set": s})
        results["LIVE ridge"] = run(df, SETS["LIVE"], ridge, f"LIVE ridge lag {a.lag}", {"exp": "sets", "lag": a.lag, "set": "LIVE", "model": "ridge"})
    else:
        df = load(labels, a.lag)
        grid = [dict(num_leaves=nl, max_depth=md, min_child_samples=mc, n_estimators=ne)
                for nl, md in ((7, 3), (15, 4), (31, 6)) for mc in (200, 1000) for ne in (150, 400)]
        for i, kw in enumerate(grid):
            results[i] = run(df, SETS[a.set], lgbm(**kw), f"{a.set} lag {a.lag} #{i} {kw}",
                             {"exp": "tune", "lag": a.lag, "set": a.set, "params": kw})
        srs = [r["sharpe_market"] for r in results.values()]
        n_trials = N_PRIOR_TRIALS + len(srs)
        best = max(results, key=lambda k: results[k]["sharpe_market"])
        dsr = deflated_sharpe(srs, results[best]["sharpe_market"], results[best]["market_pnl"], n_trials)
        print(f"best #{best} {grid[best]}: per-market Sharpe {results[best]['sharpe_market']:.3f}, "
              f"deflated Sharpe ratio (P true Sharpe > 0) {dsr:.3f} over {n_trials} trials", flush=True)
        log_variant({"name": "tune summary", "best": best, "params": grid[best], "dsr": dsr, "n_trials": n_trials})
    out = {k: {kk: vv for kk, vv in v.items() if kk != "market_pnl"} for k, v in results.items()}
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / f"{a.exp}.json").write_text(json.dumps(out, indent=1, default=float))


if __name__ == "__main__":
    main()
