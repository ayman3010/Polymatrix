"""Clustered statistics for P&L per USD and per-share markouts.

ratio_clustered: r = sum(y) / sum(x) with a standard error clustered by `cluster` (ratio estimator).
mean_clustered: mean of y per row with a standard error clustered by `cluster`.
"""
from __future__ import annotations

import numpy as np
import pandas as pd


def ratio_clustered(y, x, cluster) -> tuple[float, float, float, int]:
    df = pd.DataFrame({"y": np.asarray(y, float), "x": np.asarray(x, float), "c": np.asarray(cluster)})
    if df.empty or df.x.sum() == 0:
        return float("nan"), float("nan"), float("nan"), 0
    g = df.groupby("c")[["y", "x"]].sum()
    r = g.y.sum() / g.x.sum()
    e = g.y - r * g.x
    n = len(g)
    se = float(np.sqrt((e ** 2).sum() * n / max(n - 1, 1)) / g.x.sum())
    return float(r), se, (r / se if se > 0 else float("nan")), n


def mean_clustered(y, cluster) -> tuple[float, float, float, int]:
    y = np.asarray(y, float)
    return ratio_clustered(y, np.ones_like(y), cluster)


def bonferroni_z(n_variants: int, alpha: float = 0.05) -> float:
    from scipy.stats import norm
    return float(norm.ppf(1 - alpha / (2 * n_variants)))
