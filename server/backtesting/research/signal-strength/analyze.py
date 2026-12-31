"""Rank the signals of the grid (build_grid.py) by how well they predict the Polymarket Up mid.

    server/.venv/bin/python server/backtesting/research/signal-strength/analyze.py [--grid DIR] [--out results.json]

Plan: docs/research/strategy-lab/signal_strength_plan_2026-10-31.md (discovery Oct 5-20, holdout Oct 21-30, box clock
BTC Oct 25-31 as a second check). Prints tables and writes one JSON file with every number of the report.
"""
from __future__ import annotations

import argparse
import glob
import json
import os
from pathlib import Path

import numpy as np
import pandas as pd

GRID = Path("./data/research/signal-strength/grid")
HORIZONS = (0.25, 0.5, 1, 2, 5, 10)
LOOKBACKS = (0.25, 0.5, 1, 2, 5)
SOURCES = ("spot_trade", "perp_trade", "spot_mid", "perp_mid", "spot_micro", "perp_micro")
DISCOVERY = ("2026-10-05", "2026-10-20")
HOLDOUT = ("2026-10-21", "2026-10-30")
TAU_BUCKETS = ((180, 295), (60, 180), (5, 60))
BONFERRONI_T = 4.0
EVENT_C = 2.0          # event: model fair value moves 2c or more within 1 s


SAMPLE_US = 500_000    # the IC and R² tables use one row per 500 ms (the rows are autocorrelated anyway)


def day_files(kind, coin, lo, hi):
    return [f for f in sorted(glob.glob(str(GRID / kind / coin / "*.parquet")))
            if lo <= os.path.basename(f)[:10] <= hi]


def prepare(df: pd.DataFrame) -> pd.DataFrame:
    df["row_ok"] = df.valid & (df.spread <= 0.0301) & df.mid.between(0.10, 0.90)
    m = df.mid * 100
    for c in [c for c in df.columns if c.startswith("fair_")]:
        df["gap_" + c[5:]] = (df[c] - m).astype(np.float32)
    for h in HORIZONS:
        df[f"y_{h}"] = ((df[f"mid_{h}"] - df.mid) * 100).astype(np.float32)
    df["y_settle"] = (df.outcome * 100 - m).astype(np.float32)
    return df


def load(kind: str, coin: str, lo: str, hi: str, events=None) -> pd.DataFrame:
    """Sampled rows (row_ok only) of the days lo..hi; with `events` (a dict), also add each day's event paths."""
    parts = []
    for f in day_files(kind, coin, lo, hi):
        df = prepare(pd.read_parquet(f))
        df["day"] = os.path.basename(f)[:10]
        if events is not None:
            for src in EVENT_SOURCES:
                acc = events.setdefault(src, [])
                e = event_paths(df, src)
                if e is not None:
                    acc.append(e)
        parts.append(df[df.row_ok & (df.t % SAMPLE_US == 0)].drop(columns=[c for c in df.columns if c.startswith(("mid_", "fair_"))]))
    return pd.concat(parts, ignore_index=True) if parts else pd.DataFrame()


def features(df: pd.DataFrame) -> list[str]:
    cols = [f"gap_{s}" for s in ("cl",) + SOURCES]
    cols += [f"mom_{s}_{L}" for s in SOURCES for L in LOOKBACKS]
    cols += [f"{m}_{k}" for m in ("spot", "perp") for k in ("imb1", "imb5", "imb20", "imb5bp", "flow1", "flow5")]
    cols += ["pm_imb", "pm_flow5"]
    cols += [c for c in df.columns if c.startswith("btc_mom_")]
    cols += [c for c in df.columns if c.startswith(("mom_cb_", "gap_cb_"))]
    return [c for c in cols if c in df.columns]


def ic_t(x: np.ndarray, y: np.ndarray, g: np.ndarray):
    """Correlation of x and y, and its t value with the errors clustered by market g."""
    ok = np.isfinite(x) & np.isfinite(y)
    x, y, g = x[ok], y[ok], g[ok]
    if len(x) < 1000 or x.std() == 0:
        return np.nan, np.nan, 0
    x = (x - x.mean()) / x.std()
    y = (y - y.mean()) / y.std()
    b = (x * y).mean()
    e = y - b * x
    s = pd.Series(x * e).groupby(g).sum().values
    se = np.sqrt((s ** 2).sum()) / (x ** 2).sum()
    return float(b), float(b / se), int(len(np.unique(g)))


def ic_table(df: pd.DataFrame, feats, targets):
    d = df
    g = d.S.values
    out = {}
    for f in feats:
        x = d[f].values.astype(float)
        out[f] = {}
        for y in targets:
            ic, t, n = ic_t(x, d[y].values.astype(float), g)
            out[f][y] = {"ic": ic, "t": t, "markets": n}
    return out


def ridge_fit(X, y, lam=1.0):
    mu, sd = X.mean(0), X.std(0)
    sd[sd == 0] = 1
    Z = (X - mu) / sd
    A = Z.T @ Z + lam * len(Z) * 1e-4 * np.eye(Z.shape[1])
    w = np.linalg.solve(A, Z.T @ (y - y.mean()))
    return mu, sd, w, y.mean()


def ridge_r2(train, test, cols, y):
    a = train[cols + [y]].dropna()
    b = test[cols + [y]].dropna()
    if len(a) < 1000 or len(b) < 1000:
        return np.nan
    mu, sd, w, m = ridge_fit(a[cols].values.astype(float), a[y].values.astype(float))
    p = ((b[cols].values - mu) / sd) @ w + m
    yy = b[y].values
    return float(1 - ((yy - p) ** 2).sum() / ((yy - yy.mean()) ** 2).sum())


def groups(feats):
    g = {
        "binance spot trade (bots now)": [f for f in feats if f.startswith(("mom_spot_trade", "gap_spot_trade"))],
        "+ perp trade": [f for f in feats if f.startswith(("mom_perp_trade", "gap_perp_trade"))],
        "+ book mids and microprices": [f for f in feats if f.startswith(("mom_spot_mid", "mom_perp_mid", "mom_spot_micro",
                                                                           "mom_perp_micro", "gap_spot_mid", "gap_perp_mid",
                                                                           "gap_spot_micro", "gap_perp_micro"))],
        "+ book imbalance": [f for f in feats if "_imb" in f and not f.startswith("pm_")],
        "+ trade flow": [f for f in feats if "_flow" in f and not f.startswith("pm_")],
        "+ chainlink gap": ["gap_cl"],
        "+ polymarket own book": ["pm_imb", "pm_flow5"],
        "+ btc (cross coin)": [f for f in feats if f.startswith("btc_mom_")],
        "+ coinbase": [f for f in feats if f.startswith(("mom_cb_", "gap_cb_"))],
    }
    return {k: v for k, v in g.items() if v}


def stacked_r2(train, test, feats, y):
    """R² on the test days as each feature group is added, in the order of `groups`."""
    cols, out = [], {}
    for name, add in groups(feats).items():
        cols = cols + add
        out[name] = ridge_r2(train, test, cols, y)
    return out


def alone_r2(train, test, feats, y):
    return {name: ridge_r2(train, test, cols, y) for name, cols in groups(feats).items()}


EVENT_SOURCES = ("cl", "spot_trade", "perp_trade", "spot_mid", "perp_mid", "cb_trade", "cb_mid")
OFFSETS = (-10, -5, 0, 1, 2, 3, 5, 10, 20, 50, 100)


def event_paths(df: pd.DataFrame, src: str):
    """Moves of EVENT_C or more in the source's 1 s model momentum (first per 2 s per market), on one day's full
    100 ms rows. Returns the signed Up mid path (cents) from 1 s before each event: offset k is k * 100 ms."""
    if src == "cl":
        f = df.fair_cl.values
        x = f - np.r_[np.full(10, np.nan), f[:-10]]
    elif f"mom_{src}_1" in df.columns:
        x = df[f"mom_{src}_1"].values
    else:
        return None
    S = df.S.values
    mid = df.mid.values * 100
    ok = df.row_ok.values & np.isfinite(x) & (np.abs(x) >= EVENT_C)
    keep, last = [], {}
    for i in np.flatnonzero(ok):
        if i - last.get(S[i], -10**9) >= 20:
            keep.append(i)
            last[S[i]] = i
    idx = np.array(keep, dtype=int)
    n, kmax = len(df), max(OFFSETS)
    idx = idx[(idx >= 10) & (idx + kmax < n)]
    idx = idx[(S[idx - 10] == S[idx]) & (S[idx + kmax] == S[idx])]
    if len(idx) == 0:
        return None
    sign = np.sign(x[idx])
    path = np.stack([sign * (mid[idx + k] - mid[idx - 10]) for k in OFFSETS], 1)
    return {"path": path, "move": np.abs(x[idx]), "spread": df.spread.values[idx] * 100, "S": S[idx]}


def event_summary(parts):
    if not parts:
        return None
    path = np.concatenate([p["path"] for p in parts])
    S = np.concatenate([p["S"] for p in parts])
    m = np.nanmean(path, 0)
    pc = {k: float(v) for k, v in zip(OFFSETS, m)}
    i50, i2, i5 = OFFSETS.index(50), OFFSETS.index(2), OFFSETS.index(5)
    rest = path[:, i50] - path[:, i2]
    se = pd.Series(rest).groupby(S).sum()
    cnt = pd.Series(np.isfinite(rest).astype(float)).groupby(S).sum()
    t = float(np.nanmean(rest) / (np.sqrt(((se - cnt * np.nanmean(rest)) ** 2).sum()) / np.isfinite(rest).sum()))
    return {"events": int(len(path)), "markets": int(len(np.unique(S))),
            "model_move_c": float(np.nanmean(np.concatenate([p["move"] for p in parts]))),
            "half_spread_c": float(np.nanmean(np.concatenate([p["spread"] for p in parts])) / 2), "path_c": pc,
            "open_after_200ms_c": pc[50] - pc[2], "open_after_200ms_t": t, "open_after_500ms_c": pc[50] - pc[5]}


def pass_through(df: pd.DataFrame, src="perp_trade", L=1, y="y_5"):
    """Slope of the 5 s mid change on the model momentum, per time-to-end bucket (1 = full repricing)."""
    d = df
    out = {}
    for lo, hi in TAU_BUCKETS:
        b = d[(d.tau >= lo) & (d.tau < hi)][[f"mom_{src}_{L}", y]].dropna()
        x, yy = b.iloc[:, 0].values, b.iloc[:, 1].values
        out[f"{lo}-{hi}s"] = float((x * yy).sum() / (x * x).sum()) if len(b) else np.nan
    return out


def run(args):
    results = {}
    for coin in ("btc", "eth", "sol"):
        ev = {}
        disc = load("pmdata", coin, *DISCOVERY)
        hold = load("pmdata", coin, *HOLDOUT, events=ev)
        if disc.empty or hold.empty:
            continue
        feats = features(disc)
        targets = [f"y_{h}" for h in HORIZONS] + ["y_settle"]
        r = {"rows": {"discovery": int(len(disc)), "holdout": int(len(hold))},
             "markets": {"discovery": int(disc.S.nunique()), "holdout": int(hold.S.nunique())}}
        r["ic_discovery"] = ic_table(disc, feats, targets)
        r["ic_holdout"] = ic_table(hold, feats, targets)
        r["r2_stacked"] = {y: stacked_r2(disc, hold, feats, y) for y in ("y_0.5", "y_1", "y_2", "y_5")}
        r["r2_alone"] = {y: alone_r2(disc, hold, feats, y) for y in ("y_0.5", "y_1", "y_5")}
        r["events"] = {s: event_summary(p) for s, p in ev.items()}
        r["pass_through"] = {s: pass_through(hold, s) for s in ("spot_trade", "perp_trade")}
        results[coin] = r
        del disc, hold
        print_coin(coin, r)
    ev = {}
    box = load("recorder", "btc", "2026-10-25", "2026-10-31", events=ev)
    if not box.empty:
        feats = features(box)
        targets = [f"y_{h}" for h in HORIZONS]
        rb = {"rows": int(len(box)), "markets": int(box.S.nunique()), "ic_holdout": ic_table(box, feats, targets),
              "events": {s: event_summary(p) for s, p in ev.items()}}
        tr = box[box.day <= "2026-10-28"]
        te = box[box.day > "2026-10-28"]
        no_cb = [f for f in feats if "cb_" not in f]
        rb["r2_stacked"] = {y: stacked_r2(tr, te, no_cb, y) for y in ("y_0.5", "y_1", "y_5")}
        results["btc_box"] = rb
        print_coin("btc_box", rb)
        if "mom_cb_trade_0.5" in box.columns:
            cbd = box[box["mom_cb_trade_0.5"].notna() & box["mom_spot_trade_0.5"].notna()]
            cf = [f for f in feats if f.startswith(("mom_cb_", "mom_spot_trade", "mom_perp_trade", "gap_cb", "gap_spot_trade", "gap_perp_trade"))]
            rc = {"rows": int(len(cbd)), "markets": int(cbd.S.nunique()), "ic_holdout": ic_table(cbd, cf, targets)}
            half = cbd.t.median()
            rc["r2_stacked"] = {y: stacked_r2(cbd[cbd.t <= half], cbd[cbd.t > half],
                                              [f for f in cf if not f.startswith(("mom_spot_mid", "gap_spot_mid"))], y)
                                for y in ("y_0.5", "y_1", "y_5")}
            rc["events"] = {}
            results["btc_coinbase"] = rc
            print_coin("btc_coinbase (Oct 31 only)", rc)
    Path(args.out).write_text(json.dumps(results, indent=1, default=float))
    print("wrote", args.out)


def print_coin(coin, r):
    print(f"\n===== {coin}")
    ic = r["ic_holdout"]
    rows = sorted(ic, key=lambda f: -abs(ic[f]["y_1"]["ic"] if ic[f]["y_1"]["ic"] == ic[f]["y_1"]["ic"] else 0))
    print("top features by holdout IC with the 1 s mid change (ic, t):")
    for f in rows[:20]:
        print(f"  {f:22s} " + "  ".join(f"{y[2:]}:{ic[f][y]['ic']:+.3f}({ic[f][y]['t']:5.1f})"
                                       for y in ("y_0.5", "y_1", "y_5", "y_settle") if y in ic[f]))
    print("holdout R² as groups are added:")
    for y, d in r["r2_stacked"].items():
        print("  ", y, "  ".join(f"{k}: {v:.3f}" for k, v in d.items()))
    print("event study (holdout):")
    for s, e in r["events"].items():
        if e:
            print(f"  {s:11s} n={e['events']:6d} move={e['model_move_c']:.1f}c path@0={e['path_c'][0]:.2f} "
                  f"@0.2s={e['path_c'][2]:.2f} @0.5s={e['path_c'][5]:.2f} @5s={e['path_c'][50]:.2f} "
                  f"@10s={e['path_c'][100]:.2f} open after 0.2s={e['open_after_200ms_c']:.2f}c (t {e['open_after_200ms_t']:.1f}) half spread={e['half_spread_c']:.2f}c")
    if "pass_through" in r:
        print("pass-through by time to end:", r["pass_through"])


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--grid", default=str(GRID))
    ap.add_argument("--out", default=str(GRID.parent / "results.json"))
    a = ap.parse_args()
    GRID = Path(a.grid)
    run(a)
