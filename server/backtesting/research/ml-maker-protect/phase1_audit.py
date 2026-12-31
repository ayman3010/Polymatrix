"""Phase 1 of the ML maker-protect plan: reproduce the signal-strength R², then test what the R² is made of.

    server/.venv/bin/python server/backtesting/research/ml-maker-protect/phase1_audit.py [--out phase1.json]

1. Reproduction: BTC PMData stacked R² (y_0.5) must match signal-strength results.json to 3 decimals.
2. Bounce test: holdout R² of feature sets with and without Binance, on the PMData and the box-clock grids.
   `pm_only` uses only the Polymarket book (past mid changes, imbalance, flow, spread): no Binance at all.
3. Speed curve: Binance features taken Δ ms late (shift inside each market), Δ = 0..1000 ms.
4. Ridge vs. LightGBM on the same rows and target (diagnostic; the decision test is on the maker target).
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("ss", HERE.parent / "signal-strength" / "analyze.py")
A = importlib.util.module_from_spec(spec)
spec.loader.exec_module(A)

ROOT = Path("./data/research/signal-strength")
MID_LAGS = (0.5, 1, 2, 5)          # past mid changes, seconds
SHIFTS_MS = (0, 100, 200, 300, 500, 1000)
TARGETS = ("y_0.5", "y_1", "y_2", "y_5")


def load(kind, coin, lo, hi):
    """Like analyze.load, plus past mid changes and Binance features shifted late by each Δ (100 ms rows)."""
    parts = []
    for f in A.day_files(kind, coin, lo, hi):
        df = A.prepare(pd.read_parquet(f))
        df["day"] = Path(f).name[:10]
        g = df.groupby("S", sort=False)
        for L in MID_LAGS:
            df[f"dmid_{L}"] = ((df.mid - g.mid.shift(int(L * 10))) * 100).astype(np.float32)
        bin_cols = speed_cols(A.features(df))
        for d in SHIFTS_MS[1:]:
            k = d // 100
            sh = g[bin_cols].shift(k)
            # a late Binance value still meets the Polymarket mid of now: the gap is rebuilt with today's mid
            for c in bin_cols:
                if c.startswith("gap_"):
                    sh[c] = sh[c] + (g.mid.shift(k) - df.mid) * 100
            sh.columns = [f"{c}@{d}" for c in bin_cols]
            df = pd.concat([df, sh.astype(np.float32)], axis=1)
        keep = df.row_ok & (df.t % A.SAMPLE_US == 0)
        parts.append(df[keep].drop(columns=[c for c in df.columns if c.startswith(("mid_", "fair_"))]))
        print("loaded", f, flush=True)
    return pd.concat(parts, ignore_index=True)


def speed_cols(feats):
    """Binance trade features used in the speed curve (a subset, to keep the shifted copies in memory)."""
    return [f for f in feats if f.startswith(("mom_spot_trade", "mom_perp_trade", "gap_spot_trade", "gap_perp_trade"))
            or f in ("perp_imb1", "perp_flow1", "spot_imb1", "spot_flow1")]


def sets(feats):
    binance = [f for f in feats if f.startswith(("mom_", "gap_spot", "gap_perp", "spot_", "perp_"))]
    pm = [f"dmid_{L}" for L in MID_LAGS] + ["pm_imb", "pm_flow5", "spread"]
    return {
        "study (all features)": feats,
        "pm_only (no Binance)": pm,
        "binance momentum only (no -mid)": [f for f in binance if f.startswith("mom_")],
        "binance gap only": [f for f in binance if f.startswith("gap_")],
        "binance all": binance,
        "study + past mid changes": feats + [f"dmid_{L}" for L in MID_LAGS],
    }, binance, pm


def lgbm_r2(train, test, cols, y, seed=0):
    import lightgbm as lgb
    a = train[cols + [y]].dropna(subset=[y])
    b = test[cols + [y]].dropna(subset=[y])
    m = lgb.LGBMRegressor(n_estimators=400, learning_rate=0.05, num_leaves=15, max_depth=4, min_child_samples=500,
                          subsample=0.8, subsample_freq=1, colsample_bytree=0.8, reg_lambda=1.0, random_state=seed,
                          verbose=-1)
    m.fit(a[cols], a[y])
    p = m.predict(b[cols])
    yy = b[y].values
    return float(1 - ((yy - p) ** 2).sum() / ((yy - yy.mean()) ** 2).sum())


def study(tr, te, label):
    feats = [f for f in A.features(tr) if "cb_" not in f]   # Coinbase starts Oct 31: as the study, leave it out
    S, binance, pm = sets(feats)
    out = {"rows": {"train": len(tr), "test": len(te)}, "markets": {"train": int(tr.S.nunique()), "test": int(te.S.nunique())}}
    out["r2_sets"] = {name: {y: A.ridge_r2(tr, te, cols, y) for y in TARGETS} for name, cols in S.items()}
    speed = {}
    for d in SHIFTS_MS:
        sc = speed_cols(feats)
        bc = sc if d == 0 else [f"{c}@{d}" for c in sc]
        speed[d] = {"binance_only": {y: A.ridge_r2(tr, te, bc, y) for y in ("y_0.5", "y_1")},
                    "binance+pm": {y: A.ridge_r2(tr, te, bc + pm, y) for y in ("y_0.5", "y_1")}}
    out["speed_curve"] = speed
    out["tree_vs_ridge"] = {}
    for name in ("study (all features)", "study + past mid changes"):
        cols = S[name]
        out["tree_vs_ridge"][name] = {y: {"ridge": A.ridge_r2(tr, te, cols, y), "lgbm": lgbm_r2(tr, te, cols, y)}
                                      for y in ("y_0.5", "y_1")}
    print(f"\n===== {label}", json.dumps(out, indent=1, default=float), flush=True)
    return out


def main(a):
    res = json.loads(Path(a.out).read_text()) if a.box_only else {}
    if a.box_only:
        box = load("recorder", "btc", "2026-10-25", "2026-10-31")
        res["btc_box"] = study(box[box.day <= "2026-10-28"], box[box.day > "2026-10-28"], "btc box clock (Oct 25-28 -> 29-31)")
        Path(a.out).write_text(json.dumps(res, indent=1, default=float))
        return
    ref = json.loads((ROOT / "results.json").read_text())
    disc = load("pmdata", "btc", *A.DISCOVERY)
    hold = load("pmdata", "btc", *A.HOLDOUT)
    feats = A.features(disc)
    rep = A.stacked_r2(disc, hold, feats, "y_0.5")
    res["reproduction"] = {k: {"ours": v, "study": ref["btc"]["r2_stacked"]["y_0.5"][k],
                               "match_3dp": round(v, 3) == round(ref["btc"]["r2_stacked"]["y_0.5"][k], 3)}
                           for k, v in rep.items()}
    print(json.dumps(res["reproduction"], indent=1), flush=True)
    res["btc_pmdata"] = study(disc, hold, "btc pmdata clock (Oct 5-20 -> Oct 21-30)")
    del disc, hold
    box = load("recorder", "btc", "2026-10-25", "2026-10-31")
    res["btc_box"] = study(box[box.day <= "2026-10-28"], box[box.day > "2026-10-28"], "btc box clock (Oct 25-28 -> 29-31)")
    Path(a.out).write_text(json.dumps(res, indent=1, default=float))
    print("wrote", a.out)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(ROOT.parent / "ml-maker-protect" / "phase1.json"))
    ap.add_argument("--box-only", action="store_true", help="redo only the box-clock part of an existing --out file")
    args = ap.parse_args()
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    main(args)
