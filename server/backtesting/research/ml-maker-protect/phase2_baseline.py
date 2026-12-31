"""Phase 2: the naive maker baseline from the maker labels (phase2_labels.py).

Naive maker: always a 5-share bid at the best bid of each token, re-posted every second, never cancelled early.
Per fill (a row weighted by its p_fill): markouts at 0, 1, 5, 30, 60 s and settlement, t clustered by market, and the
P&L split at 5 s: spread captured (mid at post - our price), adverse selection (mid 5 s after the fill - mid at post)
and rebate. Per quote-second: p_fill x the 5 s markout. Splits by time to expiry, price, queue and spread.
Power: fills for t = 2 at a gain of +1c per fill, with the cluster design effect.

Run: server/.venv/bin/python server/backtesting/research/ml-maker-protect/phase2_baseline.py
Out: ./data/research/ml-maker-protect/phase2_baseline.json
"""
from __future__ import annotations

import json
import math
from pathlib import Path

import numpy as np
import pandas as pd

LABELS = Path("./data/research/ml-maker-protect/labels")
OUT = LABELS.parent / "phase2_baseline.json"
KEYS = ["mk0", "mk1", "mk5", "mk30", "mk60", "mk_settle"]


def load() -> pd.DataFrame:
    df = pd.concat([pd.read_parquet(p) for p in sorted(LABELS.glob("[!.]*.parquet"))], ignore_index=True)
    df["day"] = pd.to_datetime(df["t_us"], unit="us").dt.strftime("%Y-%m-%d")
    df["mid_post"] = (df["bid"] + df["ask"]) / 2
    df["rebate"] = 0.2 * 0.07 * df["bid"] * (1 - df["bid"]) * 100
    df["spread_c"] = (df["mid_post"] - df["bid"]) * 100
    df["adverse_c"] = df["mk5"] - df["rebate"] - df["spread_c"]
    return df


def clustered(df: pd.DataFrame, col: str) -> dict:
    """Fill-weighted mean of `col` over rows that filled, with t clustered by market."""
    d = df[(df["p_fill"] > 0) & df[col].notna()]
    w, x = d["p_fill"].to_numpy(), d[col].to_numpy()
    if w.sum() == 0:
        return {"fills": 0}
    m = float((w * x).sum() / w.sum())
    g = (d.assign(u=w * (x - m)).groupby("slug")["u"].sum()).to_numpy()
    se = math.sqrt((g ** 2).sum()) / w.sum()
    sd = math.sqrt(float((w * (x - m) ** 2).sum() / w.sum()))
    se_iid = sd / math.sqrt(w.sum())
    return {"fills": round(float(w.sum()), 1), "mean_c": round(m, 3), "sd_c": round(sd, 2),
            "t": round(m / se, 2) if se > 0 else None, "design_effect": round((se / se_iid) ** 2, 2) if se_iid else None}


def split(df: pd.DataFrame, by: str, bins) -> list[dict]:
    out = []
    for key, g in df.groupby(pd.cut(df[by], bins), observed=True):
        r = clustered(g, "mk5")
        out.append({"bucket": str(key), "quotes": len(g), "fill_rate": round(float(g["p_fill"].mean()), 3),
                    "mk5": r.get("mean_c"), "t": r.get("t"),
                    "per_quote_c": round(float((g["p_fill"] * g["mk5"].fillna(0)).mean()), 3)})
    return out


def main() -> None:
    df = load()
    fills = df["p_fill"].sum()
    res = {"quotes": len(df), "markets": int(df["slug"].nunique()), "days": sorted(df["day"].unique()),
           "fill_rate": round(float(df["p_fill"].mean()), 3), "fills_per_day": round(float(fills / df["day"].nunique()), 0),
           "per_fill": {k: clustered(df, k) for k in KEYS},
           "split_5s": {k: clustered(df, k) for k in ("spread_c", "adverse_c", "rebate")},
           "per_quote_second_c": round(float((df["p_fill"] * df["mk5"].fillna(0)).mean()), 3),
           "by_day": [{"day": d, **clustered(g, "mk5")} for d, g in df.groupby("day")],
           "by_tte": split(df, "tte_s", [0, 30, 60, 120, 180, 240, 300]),
           "by_price": split(df, "bid", [0, 0.2, 0.4, 0.6, 0.8, 1]),
           "by_queue": split(df, "queue", [0, 50, 200, 1000, 1e9]),
           "by_spread": split(df.assign(sp=(df["ask"] - df["bid"]) * 100), "sp", [0, 1.01, 2.01, 100])}
    m5 = res["per_fill"]["mk5"]
    res["power_fills_for_1c"] = round((2 * m5["sd_c"] / 1.0) ** 2 * (m5["design_effect"] or 1))
    OUT.write_text(json.dumps(res, indent=1))
    print(f"{res['quotes']} quote-seconds, {res['markets']} markets, {len(res['days'])} days, "
          f"fill rate {res['fill_rate']}, {res['fills_per_day']:.0f} fills per day")
    for k in KEYS:
        r = res["per_fill"][k]
        print(f"  {k:<10} {r['mean_c']:+.2f}c  sd {r['sd_c']:.1f}  t {r['t']}  design {r['design_effect']}")
    print("  split 5 s:", {k: v["mean_c"] for k, v in res["split_5s"].items()})
    print(f"  per quote-second {res['per_quote_second_c']:+.3f}c; power at +1c: {res['power_fills_for_1c']} fills")
    for name in ("by_day", "by_tte", "by_price", "by_queue", "by_spread"):
        print(name)
        for r in res[name]:
            print("   ", r)


if __name__ == "__main__":
    main()
