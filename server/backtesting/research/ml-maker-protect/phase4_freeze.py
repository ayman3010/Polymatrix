"""Freeze the maker quote filter: train the chosen setting on all labelled days and save the model and its spec.

Chosen in phase4_models.py --exp tune (LIVE_ACT features, 100 ms decision delay): setting #4, LightGBM 150 trees,
15 leaves, depth 4, at least 200 rows per leaf. Rule: post the 5-share bid at the best bid of a token for the next
second only when the forecast of the quote value is above 0.

Also prints the SD and design effect of the 5 s markout of the kept fills in the walk-forward test (power).
Out: frozen/mlmaker_v1.txt (LightGBM model) and frozen/mlmaker_v1.json (features, signs, delay, threshold, sha256).

Run: server/.venv/bin/python server/backtesting/research/ml-maker-protect/phase4_freeze.py
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import math
from pathlib import Path

import numpy as np
from lightgbm import LGBMRegressor

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("phase4_models", HERE / "phase4_models.py")
pm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pm)

SET, LAG_MS, THRESHOLD = "LIVE_ACT", 100, 0.0
PARAMS = {**pm.BASE_LGBM, "num_leaves": 15, "max_depth": 4, "min_child_samples": 200, "n_estimators": 150}
FROZEN = HERE / "frozen"


def main() -> None:
    df = pm.load(pm.LABELS, LAG_MS)
    feats = pm.SETS[SET]
    make = lambda: LGBMRegressor(**PARAMS)
    pred = pm.walk_forward(df, feats, make)
    ok = ~np.isnan(pred)
    kept = df[ok][pred[ok] > THRESHOLD]
    filled = kept[kept["p_fill"] > 0]
    w, x = filled["p_fill"].to_numpy(), filled["mk5"].to_numpy()
    m = float((w * x).sum() / w.sum())
    sd = math.sqrt(float((w * (x - m) ** 2).sum() / w.sum()))
    g = filled.assign(u=w * (x - m)).groupby("slug")["u"].sum().to_numpy()
    design = float(((g ** 2).sum() / w.sum() ** 2) / (sd ** 2 / w.sum()))
    print(f"walk-forward kept fills: mean {m:+.3f}c, sd {sd:.2f}c, design effect {design:.2f}, "
          f"fills {w.sum():.0f}, t {m / math.sqrt((g ** 2).sum()) * w.sum():.2f}")

    d = df.dropna(subset=feats)
    model = make().fit(d[feats], d["y"])
    FROZEN.mkdir(exist_ok=True)
    path = FROZEN / "mlmaker_v1.txt"
    model.booster_.save_model(str(path))
    sha = hashlib.sha256(path.read_bytes()).hexdigest()
    spec_out = {
        "name": "mlmaker_v1", "model_file": path.name, "sha256": sha,
        "features": feats, "set": SET, "decision_delay_ms": LAG_MS, "threshold_c": THRESHOLD,
        "params": PARAMS, "train_days": sorted(d["day"].unique()), "train_rows": len(d),
        "target": "p_fill x 5 s markout per share in cents, rebate in (phase2_labels.py, lock-delay queue model)",
        "sign_flip_for_down_token": [f for f in feats if f.startswith(("mom_", "gap_", "spot_", "perp_"))]
                                    + [f for f in feats if f in pm.PM_DIR],
        "quote": "5-share post-only BUY at the best bid of the token, posted every second, cancelled after 1 s",
        "walk_forward": {"mean_c": round(m, 3), "sd_c": round(sd, 2), "design_effect": round(design, 2),
                         "fills": round(float(w.sum()))},
    }
    (FROZEN / "mlmaker_v1.json").write_text(json.dumps(spec_out, indent=1) + "\n")
    print(f"saved {path.name} sha256 {sha[:16]}, {len(d)} rows, days {spec_out['train_days'][0]}..{spec_out['train_days'][-1]}")


if __name__ == "__main__":
    main()
