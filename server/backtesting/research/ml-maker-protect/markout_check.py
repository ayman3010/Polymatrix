"""Phase 2 check: do the queue model's fills lose the same per share as the live maker fills?

The Oct 28 live maker probe (bot 094e1554) is replayed with deploy/box/calibrate_maker_fills.py. For every live
fill and every model fill, the markout is measured on one mid: the top of the book rebuilt from the box recorder
(price_change best_bid / best_ask, and book snapshots). A live fill starts at the exchange time of the print that
filled it (maker_probe_report.match_live_fill); a model fill starts at the receive time of the print that completed
it. Markout of a BUY = mid(t + h) - price, in cents, plus the maker rebate 0.2 x 0.07 x p x (1 - p).
Horizons 1, 5, 30, 60 s and settlement (the token's last mid in the recorder after the window end, 0 or 1).

Run on the Mac (SanDisk data):
  python3 server/backtesting/research/ml-maker-protect/markout_check.py --live 094e1554-790b-45d0-bd2a-3b068337c04c \
      --events <dir with order event jsonl> [--recorder "./data/sources/polymarket-recorder/raw"]
"""
from __future__ import annotations

import argparse
import bisect
import glob
import importlib.util
import json
import math
import statistics
from collections import defaultdict
from pathlib import Path

REPO = Path(__file__).resolve().parents[4]
OUT = Path("./data/research/ml-maker-protect")
HORIZONS = (1, 5, 30, 60)
MODELS = ((1.0, False), (1.0, True), (0.25, True), (0.1, True), (0.0, True))


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


cal = _load("calibrate_maker_fills", REPO / "deploy/box/calibrate_maker_fills.py")
report = cal.report
qm = _load("queue_model", Path(__file__).resolve().parent / "queue_model.py")
LOCK_GRID = [(pu, fr, cn) for pu in (0.0, 0.25, 0.5, 0.75) for fr, cn in ((1.0, True), (0.5, True), (0.25, True), (1.0, False))]
DRAWS = 8


def top_series(recorder: Path, days: list[str], tokens: set[str]) -> dict:
    """token -> (receive µs list, best bid list, best ask list) from the raw recorder."""
    rows = defaultdict(list)
    for day in days:
        for path in sorted(glob.glob(str(recorder / day / "clob_btc_5m_*.jsonl.gz"))):
            for line in report._gz_lines(path):
                r = int(line.get("r") or 0)
                frames = line.get("d")
                if isinstance(frames, str):
                    try:
                        frames = json.loads(frames)
                    except ValueError:
                        continue
                for frame in frames if isinstance(frames, list) else [frames]:
                    if not isinstance(frame, dict):
                        continue
                    kind = frame.get("event_type")
                    if kind == "price_change":
                        for ch in frame.get("price_changes") or []:
                            token = str(ch.get("asset_id"))
                            if token in tokens and ch.get("best_bid") is not None:
                                rows[token].append((r, float(ch["best_bid"]), float(ch["best_ask"])))
                    elif kind == "book":
                        token = str(frame.get("asset_id"))
                        if token in tokens:
                            bids = [float(l["price"]) for l in frame.get("bids") or []]
                            asks = [float(l["price"]) for l in frame.get("asks") or []]
                            rows[token].append((r, max(bids) if bids else 0.0, min(asks) if asks else 1.0))
    out = {}
    for token, rs in rows.items():
        rs.sort()
        out[token] = ([x[0] for x in rs], [x[1] for x in rs], [x[2] for x in rs])
    return out


def mid_at(series, t_us: int):
    times, bid, ask = series
    i = bisect.bisect_right(times, t_us) - 1
    if i < 0:
        return None
    return (bid[i] + ask[i]) / 2


def settle(series, end_us: int):
    """0 or 1 from the token's last mid at or before the window end (None when that mid is between 0.2 and 0.8)."""
    m = mid_at(series, end_us)
    return None if m is None or 0.2 < m < 0.8 else float(m >= 0.5)


def window_end_us(slug: str) -> int:
    return (int(slug.rsplit("-", 1)[1]) + 300) * 1_000_000


def markouts(price: float, t_us: int, series, end_us: int) -> dict:
    rebate = report.rebate_c(price)
    out = {}
    for h in HORIZONS:
        m = mid_at(series, t_us + h * 1_000_000)
        out[f"{h}s"] = None if m is None else (m - price) * 100 + rebate
    s = settle(series, end_us)
    out["settle"] = None if s is None else (s - price) * 100 + rebate
    return out


def stats(values: list) -> dict:
    v = [x for x in values if x is not None]
    if len(v) < 2:
        return {"n": len(v), "mean": v[0] if v else None, "sd": None, "t": None}
    m, sd = statistics.fmean(v), statistics.stdev(v)
    return {"n": len(v), "mean": round(m, 3), "sd": round(sd, 3), "t": round(m / (sd / math.sqrt(len(v))), 2)}


def summary(rows: list[dict]) -> dict:
    return {k: stats([r[k] for r in rows]) for k in [f"{h}s" for h in HORIZONS] + ["settle"]}


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--live", required=True)
    p.add_argument("--events", required=True)
    p.add_argument("--recorder", default="./data/sources/polymarket-recorder/raw")
    args = p.parse_args()
    recorder = Path(args.recorder)

    rows = report.read_events(Path(args.events), None, {args.live})
    bids = cal.live_bids(rows, args.live)
    _, fills, logged, _ = report.bids_and_fills(rows, args.live)
    fills = [f for f in fills if f["mode"] == "live"]
    days = sorted({__import__("datetime").datetime.utcfromtimestamp(b["join"] / 1e6).strftime("%Y-%m-%d")
                   for b in bids})
    # Recorder rows to 6 s after each bid's end: a taker that arrived before our cancel prints up to its hold later.
    stream, pair = cal.read_stream(recorder, [{**b, "end": b["end"] + 6_000_000} for b in bids])
    tokens = {b["token"] for b in bids}
    tops = top_series(recorder, days, tokens)
    prints, _ = report.read_prints(recorder, days, tokens)

    # Live fills: markout from the exchange time of the print that filled the bid.
    live_rows, unmatched = [], 0
    for f in fills:
        token = str(f["token_id"])
        if token not in tops:
            continue
        m = report.match_live_fill(f, prints, pair)
        if m.get("matched"):
            t_us = m["exchange_ms"] * 1000
        else:
            unmatched += 1
            t_us = f["fill_us"] - 250_000
        live_rows.append({"key": f["key"], "through": m.get("through"), "matched": bool(m.get("matched")),
                          **markouts(float(f["price"]), t_us, tops[token], window_end_us(f["market_slug"]))})

    # The bot's own logged markouts (poll time, the bot's book): a check of the rebuilt mid.
    by_h = defaultdict(list)
    for r in logged:
        if r.get("mode") == "live" and r.get("markout_c") is not None:
            by_h[f"{r['horizon_s']}s"].append(float(r["markout_c"]) + report.rebate_c(float(r["fill_price"])))
    logged_summary = {h: stats(v) for h, v in by_h.items()}

    indexed = {t: (ev, [e[0] for e in ev]) for t, ev in stream.items()}
    empty = ([], [])
    live_keys = {b["key"] for b in bids if b["filled"] > cal.EPS}
    models = []
    for fraction, cancels in MODELS:
        hit_rows, false_rows = [], []
        for b in bids:
            if b["token"] not in tops:
                continue
            other = pair.get(b["token"])
            sim = cal.simulate(b, indexed.get(b["token"], empty), indexed.get(other, empty) if other else empty,
                               fraction, cancels)
            if sim["filled"] <= cal.EPS:
                continue
            row = {"key": b["key"], **markouts(b["price"], sim["at"], tops[b["token"]], window_end_us(b["slug"]))}
            (hit_rows if b["key"] in live_keys else false_rows).append(row)
        hit_keys = {r["key"] for r in hit_rows}
        missed = [r for r in live_rows if r["key"] not in hit_keys]
        models.append({"model": f"fraction {fraction:g}" + (" + cancels" if cancels else ""),
                       "fills": len(hit_rows) + len(false_rows), "all": summary(hit_rows + false_rows),
                       "hits": summary(hit_rows), "false": summary(false_rows), "missed_live": summary(missed),
                       "missed_through": sum(1 for r in missed if r["through"]),
                       "live_through": sum(1 for r in live_rows if r["through"])})

    # The lock-delay model (queue_model.py): a grid of 16 settings, DRAWS random hold draws each. The first half of
    # the bids (by time) picks the setting; the second half tests it.
    import random
    half = bids[len(bids) // 2]["join"]
    live_by_key = {r["key"]: r for r in live_rows}

    def lock_run(pu, fr, cn, part):
        n_fill = hits = 0
        rows = []
        sel = [b for b in bids if b["token"] in tops and part(b)]
        for d in range(DRAWS):
            rng = random.Random(d)
            for b in sel:
                other = pair.get(b["token"])
                sim = qm.simulate(b, indexed.get(b["token"], empty), indexed.get(other, empty) if other else empty,
                                  fr, cn, pu, rng)
                if sim["filled"] <= cal.EPS:
                    continue
                n_fill += 1
                hits += b["key"] in live_keys
                rows.append(markouts(b["price"], sim["at"], tops[b["token"]], window_end_us(b["slug"])))
        live_part = [live_by_key[b["key"]] for b in sel if b["key"] in live_by_key]
        s5, l5 = summary(rows)["5s"]["mean"], summary(live_part)["5s"]["mean"]
        return {"p_unheld": pu, "fraction": fr, "cancels": cn, "bids": len(sel), "fills": n_fill / DRAWS,
                "live_fills": len(live_part), "recall": hits / DRAWS / max(1, len(live_part)),
                "precision": hits / max(1, n_fill), "markout": summary(rows), "live_markout": summary(live_part),
                "total_5s_c": s5 * n_fill / DRAWS, "live_total_5s_c": l5 * len(live_part)}

    first = [lock_run(pu, fr, cn, lambda b: b["join"] < half) for pu, fr, cn in LOCK_GRID]
    # Pick on the first half: fill count and total 5 s markout both within reach of live (sum of relative errors).
    best = min(first, key=lambda m: abs(m["fills"] / m["live_fills"] - 1) + abs(m["total_5s_c"] / m["live_total_5s_c"] - 1))
    second = lock_run(best["p_unheld"], best["fraction"], best["cancels"], lambda b: b["join"] >= half)
    full = [lock_run(pu, fr, cn, lambda b: True) for pu, fr, cn in LOCK_GRID]

    result = {"live_fills": len(live_rows), "unmatched_live_fills": unmatched, "live": summary(live_rows),
              "live_through": summary([r for r in live_rows if r["through"]]),
              "live_at_price": summary([r for r in live_rows if r["matched"] and not r["through"]]),
              "live_logged_by_bot": logged_summary, "models": models,
              "lock_model": {"first_half": first, "chosen": {k: best[k] for k in ("p_unheld", "fraction", "cancels")},
                             "second_half_test": second, "all_bids": full}}
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "markout_check.json").write_text(json.dumps(result, indent=1))
    print(f"live fills {len(live_rows)} (unmatched {unmatched})")
    print(f"{'group':<26} {'n':>4} " + " ".join(f"{k:>14}" for k in [f'{h}s' for h in HORIZONS] + ['settle']))

    def line(name, s):
        cells = " ".join(f"{'-' if s[k]['mean'] is None else format(s[k]['mean'], '+.2f')}"
                         f" (t {'-' if s[k]['t'] is None else s[k]['t']})".rjust(14)
                         for k in [f'{h}s' for h in HORIZONS] + ['settle'])
        print(f"{name:<26} {s['5s']['n']:>4} {cells}")

    line("live (recorder mid)", result["live"])
    line("live (bot log, poll)", {k: logged_summary.get(k, {"n": 0, "mean": None, "t": None})
                                  for k in [f'{h}s' for h in HORIZONS] + ['settle']})
    line("live, through our price", result["live_through"])
    line("live, at our price", result["live_at_price"])
    print("\nlock-delay model, all bids:")
    for m in full:
        name = f"unheld {m['p_unheld']:g} f{m['fraction']:g}" + ("+c" if m["cancels"] else "")
        print(f"  {name:<22} fills {m['fills']:6.1f}  recall {m['recall']:.2f}  1s {m['markout']['1s']['mean']:+.2f}"
              f"  5s {m['markout']['5s']['mean']:+.2f}  total 5s {m['total_5s_c']:+.0f}c")
    t = second
    print(f"chosen on the first half: unheld {best['p_unheld']:g} f{best['fraction']:g} cancels {best['cancels']}")
    print(f"second half: model fills {t['fills']:.1f} vs live {t['live_fills']}; 1s {t['markout']['1s']['mean']:+.2f} vs "
          f"{t['live_markout']['1s']['mean']:+.2f}; 5s {t['markout']['5s']['mean']:+.2f} vs {t['live_markout']['5s']['mean']:+.2f}; "
          f"total 5s {t['total_5s_c']:+.0f} vs {t['live_total_5s_c']:+.0f}c")
    print("\nold models (no lock delay):")
    for m in models:
        line(m["model"], m["all"])
        line("  hits", m["hits"])
        line("  false fills", m["false"])
        line(f"  missed live ({m['missed_through']} thr)", m["missed_live"])


if __name__ == "__main__":
    main()
