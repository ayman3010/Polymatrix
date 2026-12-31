"""Phase 5-6 checks of the paper bot "ML maker v1 (paper)" (rule mlmaker_v1) against the offline build.

1. Feature parity: each logged `ml_decision` row (the bot's 25 features and score at second S) against the offline
   row for the same token and second (phase2_labels.py labels + the signal-strength recorder grid 100 ms before,
   built as in phase4_models.load). Per feature: rows compared, correlation, median absolute difference. For the
   score: correlation, and the share of rows where the bot and the offline model make the same post / skip choice.
   Logged rows are biased to posted quotes (all of those, 1 in 20 of the others); both groups are shown.
2. Lock replay: the bot's real paper bids (`place` and `cancel` in the order event log) replayed through the
   calibrated lock-delay queue model (queue_model.py) on the box recorder, DRAWS draws; markouts on the recorder mid
   at 1, 5, 30, 60 s and settlement, rebate in. The bot's own paper fills (old queue rule) are shown beside them.
3. Offline forward test: the frozen model on the labels of the markets that end after the freeze (all quote-seconds,
   not only the bot's): the L1 forward number, independent of the bot.

Run (Mac, SanDisk data; copy the box order log first):
  server/.venv/bin/python server/backtesting/research/ml-maker-protect/phase5_paper_check.py --day 2026-11-01 [--day ...] \
      --events <folder with the box order_events/<day>.jsonl>
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import math
import random
from collections import defaultdict
from pathlib import Path

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
BOT = "d185424e-0f71-4d63-93db-a14b7baf4de3"
FREEZE_UTC_S = 1793555413            # commit 71262b90, 2026-11-01 17:50:13 UTC
DRAWS = 8
OUT = Path("./data/research/ml-maker-protect/phase5")


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


pm = _load("phase4_models", HERE / "phase4_models.py")
mc = _load("markout_check", HERE / "markout_check.py")
qm = mc.qm
FROZEN = json.loads((HERE / "frozen/mlmaker_v1.json").read_text())


def offline_rows(day: str) -> pd.DataFrame:
    """Labels of `day` joined to the grid 100 ms before (the frozen features), with the frozen model's score."""
    import lightgbm as lgb
    labels = pm.LABELS
    lab = pd.read_parquet(labels / f"{day}.parquet")
    tmp = OUT / "tmp_labels"
    tmp.mkdir(parents=True, exist_ok=True)
    for p in tmp.glob("*.parquet"):
        p.unlink(missing_ok=True)
    lab.to_parquet(tmp / f"{day}.parquet", index=False)
    df = pm.load(tmp, FROZEN["decision_delay_ms"])
    booster = lgb.Booster(model_file=str(HERE / "frozen" / FROZEN["model_file"]))
    df["score_off"] = booster.predict(df[FROZEN["features"]])
    df["sec"] = df["t_us"] // 1_000_000
    df["tok"] = np.where(df["side"] == "up", "U", "D")
    return df


def read_events(path: Path) -> list[dict]:
    rows = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            if BOT not in line and "ml_decision" not in line:
                continue
            try:
                rows.append(json.loads(line))
            except ValueError:
                continue
    return rows


def parity(events: list[dict], off: pd.DataFrame) -> dict:
    bot = []
    for r in events:
        if r.get("event") != "ml_decision" or r.get("model") != FROZEN["name"]:
            continue
        for tok, row in r["rows"].items():
            bot.append({"sec": r["sec"], "start": r["start"], "tok": tok, "score_bot": row["score"],
                        "posted": tok in r["quotes"], **{"b_" + k: v for k, v in row["x"].items()}})
    if not bot:
        return {"rows": 0}
    b = pd.DataFrame(bot)
    off = off.assign(start=off["slug"].str.rsplit("-", n=1).str[1].astype(int))
    j = b.merge(off, on=["sec", "start", "tok"], how="inner")
    out = {"bot_rows": len(b), "matched_rows": len(j), "features": {}}
    for f in FROZEN["features"]:
        x, y = pd.to_numeric(j["b_" + f], errors="coerce"), j[f].astype(float)
        ok = x.notna() & y.notna()
        out["features"][f] = {
            "both": int(ok.sum()), "bot_missing": int(x.isna().sum()), "offline_missing": int(y.isna().sum()),
            "corr": None if ok.sum() < 3 or x[ok].std() == 0 or y[ok].std() == 0 else round(float(np.corrcoef(x[ok], y[ok])[0, 1]), 3),
            "median_abs_diff": None if not ok.any() else round(float((x[ok] - y[ok]).abs().median()), 4),
            "median_offline_abs": None if not ok.any() else round(float(y[ok].abs().median()), 4)}
    sc = j[["score_bot", "score_off", "posted"]].astype(float)
    out["score_corr"] = round(float(np.corrcoef(sc["score_bot"], sc["score_off"])[0, 1]), 3) if len(sc) > 2 else None
    for name, g in (("posted_by_bot", sc[sc["posted"] == 1]), ("skipped_by_bot", sc[sc["posted"] == 0])):
        out[name] = {"rows": len(g), "offline_agrees": round(float(((g["score_off"] > 0) == (g["posted"] == 1)).mean()), 3)
                     if len(g) else None}
    return out


def bot_bids(events: list[dict]) -> list[dict]:
    places, cancels = {}, {}
    for r in events:
        if r.get("strat_id") != BOT or r.get("mode") != "paper":
            continue
        if r["event"] == "place":
            places[r["key"]] = r
        elif r["event"] == "cancel":
            cancels.setdefault(r["key"], r)
    bids = []
    for key, p in places.items():
        c = cancels.get(key)
        if c is None:
            continue
        bids.append({"key": key, "token": str(p["token_id"]), "price": float(p["price"]), "size": float(p["size"]),
                     "queue": float(p.get("queue_ahead") or 0.0), "join": p["ts_us"] + qm.ONE_WAY_US,
                     "end": c["ts_us"], "slug": p["market_slug"], "bot_filled": float(c.get("filled") or 0.0)})
    return sorted(bids, key=lambda b: b["join"])


def replay(bids: list[dict], recorder: Path) -> dict:
    if not bids:
        return {"bids": 0}
    stream, pair = mc.cal.read_stream(recorder, [{**b, "end": b["end"] + 6_000_000} for b in bids])
    days = sorted({pd.Timestamp(b["join"], unit="us").strftime("%Y-%m-%d") for b in bids})
    tops = mc.top_series(recorder, days, {b["token"] for b in bids})
    idx = {t: (ev, [e[0] for e in ev]) for t, ev in stream.items()}
    empty = ([], [])
    rows, bot_rows = [], []
    counted = [b for b in bids if b["token"] in tops and mc.window_end_us(b["slug"]) / 1e6 > FREEZE_UTC_S]
    for d in range(DRAWS):
        rng = random.Random(d)
        for b in counted:
            other = pair.get(b["token"])
            sim = qm.simulate(b, idx.get(b["token"], empty), idx.get(other, empty) if other else empty,
                              1.0, True, 0.5, rng)
            if sim["filled"] > 1e-9 and sim["at"] is not None:
                rows.append({"slug": b["slug"], **mc.markouts(b["price"], sim["at"], tops[b["token"]],
                                                              mc.window_end_us(b["slug"]))})
    for b in counted:
        if b["bot_filled"] > 1e-9:
            bot_rows.append(mc.markouts(b["price"], b["end"], tops[b["token"]], mc.window_end_us(b["slug"])))
    return {"bids": len(counted), "replay_fills_per_draw": round(len(rows) / DRAWS, 1),
            "replay_markouts": mc.summary(rows), "bot_paper_fills": len(bot_rows),
            "bot_paper_markouts_at_cancel": mc.summary(bot_rows)}


def forward(off: pd.DataFrame) -> dict:
    end_s = off["slug"].str.rsplit("-", n=1).str[1].astype(int) + 300
    d = off[end_s > FREEZE_UTC_S]
    keep = d[d["score_off"] > FROZEN["threshold_c"]]
    filled = keep[keep["p_fill"] > 0]
    return {"markets": int(d["slug"].nunique()), "quotes": len(d), "kept": len(keep),
            "per_fill_5s": pm.clustered(filled, "mk5", "p_fill"), "per_fill_60s": pm.clustered(filled, "mk60", "p_fill"),
            "per_fill_settle": pm.clustered(filled, "mk_settle", "p_fill"),
            "naive_per_fill_5s": pm.clustered(d[d["p_fill"] > 0], "mk5", "p_fill")}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--day", action="append", required=True, help="UTC day; repeat to pool days")
    ap.add_argument("--events", required=True)
    ap.add_argument("--recorder", default="./data/sources/polymarket-recorder/raw")
    a = ap.parse_args()
    events = [e for d in a.day for e in read_events(Path(a.events) / f"{d}.jsonl")]
    off = pd.concat([offline_rows(d) for d in a.day], ignore_index=True).drop_duplicates(["slug", "t_us", "side"])
    res = {"days": a.day, "parity": parity(events, off), "replay": replay(bot_bids(events), Path(a.recorder)),
           "forward": forward(off)}
    OUT.mkdir(parents=True, exist_ok=True)
    name = a.day[0] if len(a.day) == 1 else f"{a.day[0]}_{a.day[-1]}"
    (OUT / f"check_{name}.json").write_text(json.dumps(res, indent=1, default=float))
    p = res["parity"]
    print(f"parity: bot rows {p.get('bot_rows')}, matched {p.get('matched_rows')}, score corr {p.get('score_corr')}, "
          f"posted agree {p.get('posted_by_bot')}, skipped agree {p.get('skipped_by_bot')}")
    for f, s in (p.get("features") or {}).items():
        print(f"   {f:<22} n {s['both']:>5}  corr {s['corr']}  med|diff| {s['median_abs_diff']}  med|off| {s['median_offline_abs']}"
              f"  missing bot/off {s['bot_missing']}/{s['offline_missing']}")
    r = res["replay"]
    print(f"replay: bids {r.get('bids')}, lock-model fills per draw {r.get('replay_fills_per_draw')}, "
          f"5 s {r.get('replay_markouts', {}).get('5s')}; bot paper fills {r.get('bot_paper_fills')}")
    f = res["forward"]
    print(f"forward (offline, markets after the freeze): {f['markets']} markets, kept {f['kept']} of {f['quotes']}, "
          f"5 s {f['per_fill_5s']}, 60 s {f['per_fill_60s']}, naive 5 s {f['naive_per_fill_5s']}")


if __name__ == "__main__":
    main()
