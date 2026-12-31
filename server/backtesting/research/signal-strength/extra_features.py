"""Variant 3 columns of the signal strength grid for one coin and one UTC day (plan section 6).

    server/.venv/bin/python server/backtesting/research/signal-strength/extra_features.py --coin btc --day 2026-10-12
        [--pm pmdata|recorder] [--out "./data/research/signal-strength/grid_v3"]

Same rows as build_grid.py (market start S, t in µs on the box receive clock), joined on (S, t) by analyze_v3.py:
  ofi1_<m>_<L>, ofi5_<m>_<L>  order-flow imbalance at the Binance touch (L1) and over the 5 best levels, summed over
                              the last L s and divided by the mean depth of the last 300 s (m = spot, perp)
  perp_ret1_bp                the perp trade log return over the last 1 s, in bp (the same-rate events)
  age_ask, age_bid            s since the Up best ask (bid) price last changed
  ask_<d>, bid_<d>, aq_<d>, bq_<d>   the Up touch at t + d s (the taker price after a delay d)
"""
from __future__ import annotations

import argparse
import os
import sys
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import build_grid as bg  # noqa: E402

OUT = bg.VOLUME / "research/signal-strength/grid_v3"
OFI_LOOKBACKS = (0.25, 0.5, 1, 2)
DEPTH_WINDOW_US = 300_000_000
DELAYS = (0.15, 0.2, 0.3, 0.5)
LEVELS = 5


def _level_e(b0, qb0, a0, qa0, b1, qb1, a1, qa1):
    """Cont-Kukanov-Stoikov order-flow contribution of one book change at one level (arrays)."""
    return qb1 * (b1 >= b0) - qb0 * (b1 <= b0) - qa1 * (a1 <= a0) + qa0 * (a1 >= a0)


def ofi_series(market, symbol, day):
    """(r, cumulative L1 e, cumulative 5-level e, cumulative L1 depth, cumulative 5-level depth), one row per diff."""
    rows = []
    for r, bids, asks in bg.binance_book_states(market, symbol, day):
        nb, na = len(bids), len(asks)
        if nb < LEVELS or na < LEVELS:
            continue
        bk = bids.keys()[nb - LEVELS:][::-1]
        bv = bids.values()[nb - LEVELS:][::-1]
        rows.append((r, *bk, *bv, *asks.keys()[:LEVELS], *asks.values()[:LEVELS]))
    a = np.array(rows, dtype=np.float64)
    a = a[np.argsort(a[:, 0], kind="stable")]
    r = a[:, 0]
    B, QB, A, QA = (a[:, 1 + k * LEVELS:1 + (k + 1) * LEVELS] for k in range(4))
    e = _level_e(B[:-1], QB[:-1], A[:-1], QA[:-1], B[1:], QB[1:], A[1:], QA[1:])
    e = np.vstack([np.zeros((1, LEVELS)), e])
    depth = 0.5 * (QB + QA)
    return np.c_[r, np.cumsum(e[:, 0]), np.cumsum(e.sum(1)), np.cumsum(depth[:, 0]), np.cumsum(depth.sum(1))]


def _cum_at(series_t, cum, t):
    i = np.searchsorted(series_t, t, side="right") - 1
    return np.where(i >= 0, cum[np.clip(i, 0, None)], np.nan), i


def build(coin, day, source):
    sym = bg.SYMBOL[coin]
    ofi = {m: ofi_series(m, sym, day) for m in ("spot", "perp")}
    perp = bg.binance_trades("perp", sym, day)
    plp = np.log(perp[:, 1])
    parts = []
    for S, book, _outcome, _flow in bg.pm_markets(coin, day, source):
        if book is None:
            continue
        t = (S + bg.EDGE_S) * 1_000_000 + np.arange(0, (bg.WINDOW_S - 2 * bg.EDGE_S) * 10) * bg.STEP_US
        row = {"S": np.full(len(t), S, np.int64), "t": t}
        for m, o in ofi.items():
            ot = o[:, 0]
            _, i_now = _cum_at(ot, o[:, 0], t)
            _, i_old = _cum_at(ot, o[:, 0], t - DEPTH_WINDOW_US)
            n = (i_now - np.maximum(i_old, -1)).astype(float)
            for col, name in ((1, "ofi1"), (2, "ofi5")):
                dcol = col + 2
                d_now, _ = _cum_at(ot, o[:, dcol], t)
                d_old, _ = _cum_at(ot, o[:, dcol], t - DEPTH_WINDOW_US)
                mean_depth = (d_now - np.nan_to_num(d_old)) / np.where(n > 0, n, np.nan)
                c_now, _ = _cum_at(ot, o[:, col], t)
                for L in OFI_LOOKBACKS:
                    c_then, _ = _cum_at(ot, o[:, col], t - int(L * 1e6))
                    row[f"{name}_{m}_{L}"] = (c_now - c_then) / mean_depth
        row["perp_ret1_bp"] = (bg.at(perp[:, 0], plp, t) - bg.at(perp[:, 0], plp, t - 1_000_000)) * 1e4
        bt, b, a = book[:, 0], book[:, 1], book[:, 2]
        for name, px in (("age_ask", a), ("age_bid", b)):
            chg = np.r_[True, px[1:] != px[:-1]]
            row[name] = (t - bg.at(bt[chg], bt[chg], t)) / 1e6
        for d in DELAYS:
            td = t + int(d * 1e6)
            row[f"bid_{d}"] = bg.at(bt, b, td)
            row[f"ask_{d}"] = bg.at(bt, a, td)
            row[f"bq_{d}"] = bg.at(bt, book[:, 3], td)
            row[f"aq_{d}"] = bg.at(bt, book[:, 4], td)
        parts.append(pd.DataFrame(row))
    df = pd.concat(parts, ignore_index=True)
    for c in df.columns:
        if df[c].dtype == np.float64:
            df[c] = df[c].astype(np.float32)
    return df


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--coin", required=True)
    ap.add_argument("--day", required=True)
    ap.add_argument("--pm", default="pmdata", choices=("pmdata", "recorder"))
    ap.add_argument("--out", default=str(OUT))
    ap.add_argument("--force", action="store_true")
    a = ap.parse_args(argv)
    out = Path(a.out) / a.pm / a.coin / f"{a.day}.parquet"
    if out.exists() and not a.force:
        print("exists", out)
        return
    df = build(a.coin, date.fromisoformat(a.day), a.pm)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".tmp")
    df.to_parquet(tmp, index=False)
    os.replace(tmp, out)
    print(a.coin, a.day, a.pm, len(df), "rows ->", out)


if __name__ == "__main__":
    sys.exit(main())
