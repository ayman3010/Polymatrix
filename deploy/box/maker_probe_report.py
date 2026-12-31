"""Report of the live maker probe (strategy-lab/live_plan_2026-10-28.md): the live protected maker against its paper
twin, from the order event log, with the stop checks of the plan. Read only.

Run on the box:
    ~/polymarket-profiler/server/venv/bin/python ~/polymarket-profiler/deploy/box/maker_probe_report.py \\
        --live <strat id> --paper <strat id> [--since 2026-10-29T00:00] [--events ~/polymarket-profiler/order_events] \\
        [--recorder ~/polymarket-data] [--json]

Per bot: bids placed, fills, fill rate, queue ahead at join, markouts (1, 5, 30, 60 s, with the paper rebate added
as 0.2 x 0.07 x p x (1 - p)), and for live the cancel trip (send to answer, ms) and its status. A live fill is seen
by polling the exchange's order record, so its time is known only to the poll. With --recorder, each live fill is
matched to the market-channel print that filled it (a SELL of our token at or under our price, or a BUY of the
paired token at or over 1 - our price, after our bid's ack and up to the poll): the exact exchange time, whether the
print was at our price (the queue reached us) or through it (a sweep), and the size traded at our price between our
join and the fill (how much of the queue ahead of us was really there).

Stop checks (plan, section 3): fills of one token in one window over 5 shares; the 60 s markout + rebate under -2c
per share after 200 live fills; live and paper disagreeing on more than 20% of the (window, side) pairs where either
filled, after 50 such pairs.
"""
from __future__ import annotations

import argparse
import glob
import gzip
import json
import math
import os
import statistics
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
HORIZONS = (1, 5, 30, 60)
REBATE_SHARE, FEE_RATE = 0.2, 0.07
STOP_MARKOUT_C, STOP_MARKOUT_FILLS = -2.0, 200
STOP_DISAGREE, STOP_DISAGREE_PAIRS = 0.20, 50
MAX_SHARES_PER_SIDE = 5.0 + 1e-6


def rebate_c(price: float) -> float:
    return REBATE_SHARE * FEE_RATE * price * (1 - price) * 100


def read_events(directory: Path, since_us: int | None, bots: set[str]) -> list[dict]:
    rows = []
    for path in sorted(directory.glob("*.jsonl")):
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if row.get("liquidity") not in ("maker", None):
                    continue
                # Paper queue and fill lines carry no strat id: keep them, bids_and_fills finds their bid by key.
                if str(row.get("strat_id")) not in bots and not (
                        row.get("strat_id") is None and str(row.get("key") or "").startswith("paper-")):
                    continue
                if since_us is not None and row.get("ts_us", 0) < since_us:
                    continue
                rows.append(row)
    rows.sort(key=lambda r: r.get("ts_us", 0))
    return rows


def bids_and_fills(rows: list[dict], strat: str) -> tuple[dict, list[dict], list[dict], list[dict]]:
    """(bids by key, fills, markouts, cancels) of one bot. A live fill is a positive change of `matched`."""
    bids, fills, markouts, cancels = {}, [], [], []
    last_send = {}                          # order id -> the last live `send` line (queue ahead at send)
    matched = defaultdict(float)
    orders = set()                          # the bot's order ids: paper fill and markout lines carry no strat id
    for r in rows:
        event, key = r.get("event"), r.get("key")
        if r.get("strat_id") is not None:
            if str(r["strat_id"]) != strat:
                continue
            if r.get("order_id") is not None:
                orders.add(str(r["order_id"]))
        elif key not in bids and str(r.get("order_id")) not in orders:
            continue
        if event == "place" and key:                                        # paper bid
            bids[key] = {"key": key, "mode": "paper", "ts_us": r["ts_us"], "price": r.get("price"),
                         "queue_ahead": r.get("queue_ahead"), "order_id": r.get("order_id"),
                         "market_slug": r.get("market_slug"), "token_id": r.get("token_id")}
        elif event == "send" and r.get("mode") == "live":
            last_send[r.get("order_id")] = r
        elif event == "ack" and r.get("mode") == "live" and key and r.get("success") is not False:
            send = last_send.get(r.get("order_id")) or {}
            bids[key] = {"key": key, "mode": "live", "ts_us": r["ts_us"], "price": r.get("price"),
                         "queue_ahead": send.get("queue_ahead"), "order_id": r.get("order_id"),
                         "market_slug": r.get("market_slug"), "token_id": r.get("token_id"),
                         "post_ms": r.get("post_ms"), "polls": [r["ts_us"]]}
        elif event == "fill" and r.get("mode") == "paper" and key in bids:
            fills.append({**bids[key], "fill_us": r["ts_us"], "shares": float(r.get("shares") or 0),
                          "through": bool(r.get("through"))})
        elif event == "matched" and key in bids:
            delta = float(r.get("filled") or 0) - matched[key]          # matched only grows: a lower read is stale
            matched[key] = max(matched[key], float(r.get("filled") or 0))
            if delta > 1e-9:
                fills.append({**bids[key], "fill_us": r["ts_us"], "shares": delta, "through": None,
                              "poll_before_us": bids[key]["polls"][-1]})
            bids[key]["polls"].append(r["ts_us"])
        elif event == "markout" and key in bids:
            markouts.append(r)
        elif event == "cancel" and r.get("mode") == "live":
            cancels.append(r)
    return bids, fills, markouts, cancels


def mean_t(values: list[float]) -> tuple[float | None, float | None, int]:
    n = len(values)
    if n == 0:
        return None, None, 0
    m = statistics.fmean(values)
    if n < 2:
        return m, None, n
    sd = statistics.stdev(values)
    return m, (m / (sd / math.sqrt(n)) if sd > 0 else None), n


def quantile(values: list[float], q: float) -> float | None:
    if not values:
        return None
    s = sorted(values)
    return s[min(len(s) - 1, int(q * len(s)))]


# --- market-channel prints (box recorder) ---------------------------------------------------------------------


def read_prints(recorder: Path, days: list[str], tokens: set[str]) -> tuple[dict, dict]:
    """(token -> [(exchange ms, receive µs, price, size, side)], token -> paired token) from the raw recorder."""
    prints, pair = defaultdict(list), {}
    for day in days:
        for path in sorted(glob.glob(str(recorder / day / "meta_events_*.jsonl.gz*"))):
            for line in _gz_lines(path):
                meta = line.get("d") if isinstance(line.get("d"), dict) else line     # {"r": µs, "d": {"event": ...}}
                if meta.get("event") == "market":
                    ids = [str(t) for t in meta.get("tokens") or []]
                    if len(ids) == 2:
                        pair[ids[0]], pair[ids[1]] = ids[1], ids[0]
        wanted = tokens | {pair[t] for t in tokens if t in pair}
        for path in sorted(glob.glob(str(recorder / day / "clob_btc_5m_*.jsonl.gz*"))):
            for line in _gz_lines(path):
                try:
                    frames = json.loads(line["d"]) if isinstance(line.get("d"), str) else line.get("d")
                except (ValueError, TypeError):
                    continue
                for frame in frames if isinstance(frames, list) else [frames]:
                    if not isinstance(frame, dict) or frame.get("event_type") != "last_trade_price":
                        continue
                    token = str(frame.get("asset_id"))
                    if token in wanted:
                        prints[token].append((int(frame.get("timestamp") or 0), int(line.get("r") or 0),
                                              float(frame["price"]), float(frame.get("size") or 0),
                                              str(frame.get("side") or "").upper()))
    for token in prints:
        prints[token].sort()
    return prints, pair


def _gz_lines(path: str):
    try:
        with gzip.open(path, "rt", encoding="utf-8", errors="replace") as fh:
            for raw in fh:
                try:
                    yield json.loads(raw)
                except ValueError:
                    continue                    # a cut last line of a file still being written
    except (OSError, EOFError):
        return


def match_live_fill(fill: dict, prints: dict, pair: dict) -> dict:
    """The print that filled a live bid: the first one that can hit it after the ack, up to the poll that saw it."""
    token, price = str(fill["token_id"]), float(fill["price"])
    # The fill happened after the poll before the one that saw it (the ack for the first poll). A later partial
    # fill of the same bid needs no queue ahead: the queue reached us at the first one.
    first = fill.get("poll_before_us", fill["ts_us"]) <= fill["ts_us"]
    lo_ms, hi_ms = fill.get("poll_before_us", fill["ts_us"]) // 1000, fill["fill_us"] // 1000
    need = ((fill.get("queue_ahead") or 0) if first else 0) + fill["shares"]
    at_price, candidates = 0.0, []
    for ms, _, p, size, side in prints.get(token, ()):
        if ms < lo_ms or ms > hi_ms:
            continue
        if side == "SELL" and p <= price + 1e-9:
            candidates.append((ms, p, size, p < price - 1e-9))
    other = pair.get(token)
    for ms, _, p, size, side in prints.get(other, ()) if other else ():
        if lo_ms <= ms <= hi_ms and side == "BUY" and 1 - p <= price + 1e-9:
            candidates.append((ms, round(1 - p, 4), size, 1 - p < price - 1e-9))
    candidates.sort()
    if not candidates:
        return {"matched": False}
    for ms, p, size, through in candidates:
        if not through:
            at_price += size
        if through or at_price >= need - 1e-9:
            return {"matched": True, "exchange_ms": ms, "through": through, "traded_at_price_before": at_price - (0 if through else size),
                    "detect_lag_ms": hi_ms - ms}
    ms, p, size, through = candidates[-1]
    return {"matched": True, "exchange_ms": ms, "through": through, "traded_at_price_before": at_price - size,
            "detect_lag_ms": hi_ms - ms, "queue_short": True}


# --- report ---------------------------------------------------------------------------------------------------


def summarize(rows: list[dict], strat: str, prints=None, pair=None) -> dict:
    bids, fills, markouts, cancels = bids_and_fills(rows, strat)
    out = {"bids": len(bids), "fills": len(fills), "fill_rate": len(fills) / len(bids) if bids else None,
           "shares": sum(f["shares"] for f in fills)}
    queue = [b["queue_ahead"] for b in bids.values() if b.get("queue_ahead") is not None]
    out["queue_ahead_at_join"] = {"median": quantile(queue, 0.5), "p90": quantile(queue, 0.9), "n": len(queue)}
    by_key = defaultdict(dict)
    for m in markouts:
        if m.get("markout_c") is not None:
            by_key[m["key"]].setdefault(int(m["horizon_s"]), float(m["markout_c"]))
    # One markout series per bid (the first fill of a key starts it): a bid with partial fills counts once.
    first_fill = {}
    for f in fills:
        first_fill.setdefault(f["key"], f)
    marks = {}
    for h in HORIZONS:
        vals = [by_key[k][h] + rebate_c(float(f["price"])) for k, f in first_fill.items() if h in by_key.get(k, {})]
        m, t, n = mean_t(vals)
        marks[f"{h}s"] = {"mean_c_with_rebate": m, "t": t, "n": n}
    out["markouts"] = marks
    side_shares = defaultdict(float)
    for f in fills:
        side_shares[(f["market_slug"], f["token_id"])] += f["shares"]
    out["sides_over_5_shares"] = sum(1 for v in side_shares.values() if v > MAX_SHARES_PER_SIDE)
    if cancels:
        ms = [float(c["cancel_ms"]) for c in cancels if c.get("cancel_ms") is not None]
        status = defaultdict(int)
        for c in cancels:
            status[c.get("status") or "unknown"] += 1
        out["cancel"] = {"n": len(cancels), "median_ms": quantile(ms, 0.5), "p90_ms": quantile(ms, 0.9),
                         "status": dict(status)}
    if prints is not None and fills and fills[0]["mode"] == "live":
        matches = [match_live_fill(f, prints, pair or {}) for f in fills]
        found = [m for m in matches if m["matched"]]
        out["fill_kind"] = {
            "matched_to_a_print": len(found), "unmatched": len(matches) - len(found),
            "through_share": (sum(m["through"] for m in found) / len(found)) if found else None,
            "median_detect_lag_ms": quantile([m["detect_lag_ms"] for m in found], 0.5),
            "queue_reached_share_of_queue_ahead": quantile(
                [m["traded_at_price_before"] / f["queue_ahead"] for m, f in zip(matches, fills)
                 if m["matched"] and not m["through"] and f.get("queue_ahead")], 0.5)}
    out["_sides"] = {k for k in side_shares}
    return out


def disagreement(live: dict, paper: dict) -> dict:
    """Share of (market, token) sides where exactly one of the twins filled, among the sides where either did.
    The twins quote the same markets, so the same token ids."""
    a, b = live["_sides"], paper["_sides"]
    either = a | b
    differ = a ^ b
    return {"pairs": len(either), "differ": len(differ), "share": len(differ) / len(either) if either else None}


def stops(live: dict, agree: dict) -> list[str]:
    out = []
    if live["sides_over_5_shares"]:
        out.append(f"STOP: {live['sides_over_5_shares']} window sides filled over 5 shares (a quoting bug)")
    m60 = live["markouts"]["60s"]
    if m60["n"] >= STOP_MARKOUT_FILLS and m60["mean_c_with_rebate"] is not None and m60["mean_c_with_rebate"] < STOP_MARKOUT_C:
        out.append(f"STOP: 60 s markout + rebate {m60['mean_c_with_rebate']:.2f}c on {m60['n']} fills (line {STOP_MARKOUT_C}c)")
    if agree["pairs"] >= STOP_DISAGREE_PAIRS and agree["share"] is not None and agree["share"] > STOP_DISAGREE:
        out.append(f"STOP: live and paper differ on {agree['share']:.0%} of {agree['pairs']} filled sides "
                   f"(line {STOP_DISAGREE:.0%}): check the timing before more fills")
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--live", required=True, help="strat id of the live bot")
    ap.add_argument("--paper", required=True, help="strat id of the paper twin")
    ap.add_argument("--since", default=None, help="UTC start, e.g. 2026-10-29T00:00")
    ap.add_argument("--events", default=os.getenv("ORDER_EVENT_LOG_DIR") or str(REPO_ROOT / "order_events"))
    ap.add_argument("--recorder", default=None, help="the market-channel recorder root (e.g. ~/polymarket-data)")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    since_us = None
    if a.since:
        since_us = int(datetime.fromisoformat(a.since).replace(tzinfo=timezone.utc).timestamp() * 1e6)
    rows = read_events(Path(os.path.expanduser(a.events)), since_us, {a.live, a.paper})
    prints = pair = None
    if a.recorder:
        days = sorted({datetime.fromtimestamp(r["ts_us"] / 1e6, timezone.utc).date().isoformat() for r in rows})
        tokens = {str(r.get("token_id")) for r in rows if str(r.get("strat_id")) == a.live and r.get("token_id")}
        prints, pair = read_prints(Path(os.path.expanduser(a.recorder)), days, tokens)
    live = summarize(rows, a.live, prints, pair)
    paper = summarize(rows, a.paper)
    agree = disagreement(live, paper)
    report = {"live": {k: v for k, v in live.items() if k != "_sides"},
              "paper": {k: v for k, v in paper.items() if k != "_sides"},
              "twin": agree, "stops": stops(live, agree)}
    if a.json:
        print(json.dumps(report, indent=1, default=str))
        return
    for name in ("live", "paper"):
        r = report[name]
        print(f"{name}: {r['bids']} bids, {r['fills']} fills ({r['shares']:.0f} shares), fill rate "
              f"{(r['fill_rate'] or 0):.1%}, queue ahead at join median {r['queue_ahead_at_join']['median']}")
        for h, m in r["markouts"].items():
            if m["n"]:
                t = "" if m["t"] is None else f", t {m['t']:.2f}"
                print(f"  markout {h} + rebate: {m['mean_c_with_rebate']:+.2f}c on {m['n']} fills{t}")
        if "cancel" in r:
            c = r["cancel"]
            print(f"  cancel trip: median {c['median_ms']} ms, p90 {c['p90_ms']} ms, status {c['status']}")
        if "fill_kind" in r:
            print(f"  fill kind: {r['fill_kind']}")
    print(f"twin: {agree}")
    for line in report["stops"] or ["no stop check fired"]:
        print(line)


if __name__ == "__main__":
    main()
