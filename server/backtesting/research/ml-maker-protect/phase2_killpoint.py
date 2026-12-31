"""Phase 2 kill point: can a model pick maker quotes that do not lose?

Joins the maker labels (phase2_labels.py, both tokens, one row per quote-second) to the signal-strength recorder
grid (Up-token features on the box clock, 100 ms; signal-strength/build_grid.py) at the post time t. For a Down-token
row, every directional feature changes sign (Binance momentum, gaps, imbalances, flows, distance to strike).
Target: the value of the quote-second, y = p_fill x 5 s markout (0 when no draw fills), in cents per share.
Walk-forward by day: train on all earlier days, test on the next day. Models: ridge, and a shallow LightGBM.
A quote is kept when its prediction > 0. Out: the realized value of the kept quotes on the test days, per
quote-second and per fill, t clustered by market, against the naive maker (all quotes).

Run: server/.venv/bin/python server/backtesting/research/ml-maker-protect/phase2_killpoint.py
Out: ./data/research/ml-maker-protect/phase2_killpoint.json
"""
from __future__ import annotations

import json
import math
from pathlib import Path

import numpy as np
import pandas as pd
from lightgbm import LGBMRegressor
from sklearn.linear_model import Ridge
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

LABELS = Path("./data/research/ml-maker-protect/labels")
GRID = Path("./data/research/signal-strength/grid/recorder/btc")
OUT = LABELS.parent / "phase2_killpoint.json"

MOMS = [f"mom_{s}_{k}_{h}" for s in ("spot", "perp") for k in ("trade", "mid", "micro") for h in ("0.25", "0.5", "1", "2", "5")]
FAIRS = [f"fair_{s}_{k}" for s in ("spot", "perp") for k in ("trade", "mid", "micro")]
BOOKS = [f"{s}_{k}" for s in ("spot", "perp") for k in ("imb1", "imb5", "imb20", "imb5bp", "flow1", "flow5")]
PM_DIR = ["pm_imb", "pm_flow5", "delta_bp"]


def load() -> pd.DataFrame:
    lab = pd.concat([pd.read_parquet(p) for p in sorted(LABELS.glob("[!.]*.parquet"))], ignore_index=True)
    cols = ["t", "mid", "bq", "aq", "valid"] + MOMS + FAIRS + BOOKS + PM_DIR
    parts = []
    for p in sorted(GRID.glob("[!.]*.parquet")):       # whole seconds only (the label grid): 1/10 of the rows
        g = pd.read_parquet(p, columns=cols)
        parts.append(g[g["t"] % 1_000_000 == 0].astype({c: "float32" for c in cols if c not in ("t", "valid")}))
        del g
    grid = pd.concat(parts, ignore_index=True)
    df = lab.merge(grid, left_on="t_us", right_on="t", how="inner")
    sign = np.where(df["side"] == "up", 1.0, -1.0)
    for f in FAIRS:                                 # gap in cents between the Binance fair value and the Up mid
        df["gap_" + f[5:]] = (df[f] - df["mid"] * 100) * sign
    for c in MOMS + BOOKS + PM_DIR:
        df[c] = df[c] * sign
    df["y"] = df["p_fill"] * df["mk5"].fillna(0)
    df["spread_c"] = (df["ask"] - df["bid"]) * 100
    df["day"] = pd.to_datetime(df["t_us"], unit="us").dt.strftime("%Y-%m-%d")
    return df


FEATURES = (MOMS + ["gap_" + f[5:] for f in FAIRS] + BOOKS + PM_DIR
            + ["bid", "spread_c", "queue", "tte_s"])


def clustered_mean(d: pd.DataFrame, col: str, weight: str | None = None) -> dict:
    if len(d) == 0:
        return {"n": 0}
    w = d[weight].to_numpy() if weight else np.ones(len(d))
    x = d[col].fillna(0).to_numpy()
    if w.sum() <= 0:
        return {"n": 0}
    m = float((w * x).sum() / w.sum())
    g = d.assign(u=w * (x - m)).groupby("slug")["u"].sum().to_numpy()
    se = math.sqrt((g ** 2).sum()) / w.sum()
    return {"n": round(float(w.sum()), 1), "mean_c": round(m, 3), "t": round(m / se, 2) if se > 0 else None}


def evaluate(test: pd.DataFrame, keep: np.ndarray) -> dict:
    k = test[keep]
    filled = k[k["p_fill"] > 0]
    return {"quotes_kept": int(keep.sum()), "share_kept": round(float(keep.mean()), 4),
            "per_quote": clustered_mean(k, "y"), "per_fill_5s": clustered_mean(filled, "mk5", "p_fill"),
            "per_fill_1s": clustered_mean(filled, "mk1", "p_fill"),
            "per_fill_60s": clustered_mean(filled, "mk60", "p_fill"),
            "per_fill_settle": clustered_mean(filled, "mk_settle", "p_fill")}


def main() -> None:
    df = load()
    df = df[df["valid"].astype(bool)].dropna(subset=FEATURES).reset_index(drop=True)
    days = sorted(df["day"].unique())
    models = {
        "ridge": lambda: make_pipeline(StandardScaler(), Ridge(alpha=10.0)),
        "lgbm": lambda: LGBMRegressor(n_estimators=300, learning_rate=0.05, num_leaves=15, max_depth=4,
                                      min_child_samples=500, subsample=0.8, subsample_freq=1, colsample_bytree=0.8,
                                      reg_lambda=1.0, verbose=-1),
    }
    preds = {name: np.full(len(df), np.nan) for name in models}
    for i, day in enumerate(days[2:], start=2):           # at least two training days
        tr, te = df["day"].isin(days[:i]), df["day"] == day
        for name, make in models.items():
            m = make().fit(df.loc[tr, FEATURES], df.loc[tr, "y"])
            preds[name][te.to_numpy()] = m.predict(df.loc[te, FEATURES])
    test = df[~np.isnan(preds["ridge"])].copy()
    res = {"rows": len(df), "days": days, "test_days": days[2:], "naive": evaluate(test, np.ones(len(test), bool))}
    for name in models:
        p = preds[name][~np.isnan(preds["ridge"])]
        test["pred_" + name] = p
        res[name] = {"keep_pred_gt_0": evaluate(test, p > 0)}
        for q in (0.5, 0.2, 0.05, 0.01):
            cut = np.quantile(p, 1 - q)
            res[name][f"top_{q:g}"] = evaluate(test, p >= cut)
        res[name]["corr_pred_y"] = round(float(np.corrcoef(p, test["y"])[0, 1]), 4)
        res[name]["by_day_keep_gt_0"] = [{"day": d, **evaluate(g, g["pred_" + name].to_numpy() > 0)["per_quote"]}
                                         for d, g in test.groupby("day")]
    OUT.write_text(json.dumps(res, indent=1, default=float))
    print(f"rows {res['rows']}, test days {res['test_days']}")
    print("naive:", res["naive"]["per_quote"], res["naive"]["per_fill_5s"])
    for name in models:
        print(f"{name}: corr(pred, y) {res[name]['corr_pred_y']}")
        for k in ("keep_pred_gt_0", "top_0.5", "top_0.2", "top_0.05", "top_0.01"):
            r = res[name][k]
            print(f"  {k:<15} kept {r['share_kept']:.3f}  per quote {r['per_quote']}  per fill 5s {r['per_fill_5s']}"
                  f"  60s {r['per_fill_60s'].get('mean_c')}  settle {r['per_fill_settle'].get('mean_c')}")
        print("  by day (pred > 0):", res[name]["by_day_keep_gt_0"])


if __name__ == "__main__":
    main()
