"""Calibrate the paper fill model of resting bids on the live maker probe's real bids (read only).

Each live bid of the bot (ack with a key) is replayed against the box market recorder from its ack to its end
(the cancel's send, or the poll that saw the fill plus one poll) under several queue models, and each model's
fills are compared with the live outcome. A model joins the bid behind `fraction` times the displayed size at
its price (the `send` line's queue_ahead). The size ahead then shrinks by prints at our price (a SELL of the token,
or a BUY of the paired token at 1 - p) and, with `cancels`, by its share of every size drop at our level that
prints do not explain (pro rata: each cancel takes queue_ahead / level size of the drop). A print through our
price fills at once. Times are box receive µs for both the order log and the recorder, so no clock offset.

Out: per model, live-fill agreement (hits, misses, false fills), the model fill rate against live, and the
timing of model fills against the poll that saw the live fill. The paper bots use fraction 1, no cancels.

Run on the box:
  ~/polymarket-profiler/server/venv/bin/python ~/polymarket-profiler/deploy/box/calibrate_maker_fills.py \\
      --live <strat id> [--since 2026-10-28T19:36] [--events ~/polymarket-profiler/order_events] \\
      [--recorder ~/polymarket-data] [--json]
"""
from __future__ import annotations

import argparse
import bisect
import glob
import importlib.util
import json
import statistics
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("maker_probe_report", HERE / "maker_probe_report.py")
report = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(report)

FRACTIONS = (1.0, 0.5, 0.25, 0.1, 0.0)
POLL_US = 500_000
EPS = 1e-9


def live_bids(rows: list[dict], strat: str) -> list[dict]:
    """Each live bid: key, token, price, size, queue ahead at send, join µs, end µs, filled shares, fill seen µs."""
    bids, fills, _, cancels = report.bids_and_fills(rows, strat)
    seen = {}
    for f in fills:
        seen.setdefault(f["key"], f["fill_us"])
    out = []
    cancel_at = {}
    for c in cancels:
        if c.get("key"):
            cancel_at.setdefault(c["key"], c.get("cancel_send_us") or c["ts_us"])
    filled = defaultdict(float)
    for f in fills:
        filled[f["key"]] += f["shares"]
    for key, b in bids.items():
        if b["mode"] != "live":
            continue
        end = cancel_at.get(key)
        if key in seen:
            end = min(end or seen[key] + POLL_US, seen[key] + POLL_US)
        if end is None:
            continue
        out.append({"key": key, "token": str(b["token_id"]), "price": float(b["price"]), "size": 5.0,
                    "queue": float(b.get("queue_ahead") or 0.0), "join": b["ts_us"], "end": end,
                    "filled": filled.get(key, 0.0), "seen": seen.get(key), "slug": b.get("market_slug")})
    return sorted(out, key=lambda b: b["join"])


LEAD_US = 120_000_000          # level updates kept from this long before a bid's join (its level size at join)


def _spans(bids: list[dict]) -> list[tuple[int, int]]:
    """Merged [join - LEAD_US, end] time spans of the bids: only recorder rows inside them are kept."""
    spans = []
    for lo, hi in sorted((b["join"] - LEAD_US, b["end"]) for b in bids):
        if spans and lo <= spans[-1][1]:
            spans[-1] = (spans[-1][0], max(spans[-1][1], hi))
        else:
            spans.append((lo, hi))
    return spans


def _inside(spans: list, starts: list, r: int) -> bool:
    i = bisect.bisect_right(starts, r) - 1
    return i >= 0 and r <= spans[i][1]


def read_stream(recorder: Path, bids: list[dict]) -> tuple[dict, dict]:
    """token -> time-ordered [(receive µs, kind, price, size, side)] with kind trade / level (new size at a bid
    level), and the token pairs. Only rows inside the bids' time spans, and only levels at the bids' prices, are
    kept (the box has 2 GB of RAM); only the hourly files that overlap a span are read."""
    spans = _spans(bids)
    starts = [lo for lo, _ in spans]
    prices = defaultdict(set)
    for b in bids:
        prices[b["token"]].add(round(b["price"], 4))
    tokens = set(prices)
    hours = set()
    for lo, hi in spans:
        h = lo // 3_600_000_000
        while h <= hi // 3_600_000_000:
            hours.add(datetime.fromtimestamp(h * 3600, timezone.utc).strftime("%Y%m%dT%H"))
            h += 1
    days = sorted({h[:4] + "-" + h[4:6] + "-" + h[6:8] for h in hours})
    pair = {}
    for day in days:
        for path in sorted(glob.glob(str(recorder / day / "meta_events_*.jsonl.gz*"))):
            for line in report._gz_lines(path):
                meta = line.get("d") if isinstance(line.get("d"), dict) else line
                if meta.get("event") == "market":
                    ids = [str(t) for t in meta.get("tokens") or []]
                    if len(ids) == 2:
                        pair[ids[0]], pair[ids[1]] = ids[1], ids[0]
    wanted = tokens | {pair[t] for t in tokens if t in pair}
    stream = defaultdict(list)
    for day in days:
        for path in sorted(glob.glob(str(recorder / day / "clob_btc_5m_*.jsonl.gz*"))):
            if not any(f"_{h}_" in Path(path).name for h in hours if h.startswith(day.replace("-", ""))):
                continue
            for line in report._gz_lines(path):
                r = int(line.get("r") or 0)
                if not _inside(spans, starts, r):
                    continue
                try:
                    frames = json.loads(line["d"]) if isinstance(line.get("d"), str) else line.get("d")
                except (ValueError, TypeError, KeyError):
                    continue
                for frame in frames if isinstance(frames, list) else [frames]:
                    if not isinstance(frame, dict):
                        continue
                    kind = frame.get("event_type") or frame.get("type")
                    if kind == "last_trade_price":
                        token = str(frame.get("asset_id"))
                        if token in wanted:
                            stream[token].append((r, "trade", float(frame["price"]), float(frame.get("size") or 0),
                                                  str(frame.get("side") or "").upper()))
                    elif kind == "price_change":
                        for ch in frame.get("price_changes") or frame.get("changes") or []:
                            token = str(ch.get("asset_id") or frame.get("asset_id"))
                            if token in tokens and str(ch.get("side", "")).upper() == "BUY":
                                price = round(float(ch["price"]), 4)
                                if price in prices[token]:
                                    stream[token].append((r, "level", price, float(ch["size"]), "BUY"))
                    elif kind == "book":
                        token = str(frame.get("asset_id"))
                        if token in tokens:
                            for lvl in frame.get("bids") or frame.get("buys") or []:
                                price = round(float(lvl["price"]), 4)
                                if price in prices[token]:
                                    stream[token].append((r, "level", price, float(lvl["size"]), "BUY"))
    for token in stream:
        stream[token].sort(key=lambda e: e[0])
    return stream, pair


def _window(events: list, times: list, start: int, end: int) -> list:
    return events[bisect.bisect_left(times, start):bisect.bisect_right(times, end)]


def _level_before(events: list, times: list, at: int, price: float):
    """Displayed size at `price` from the last level update before `at` (None when not seen)."""
    i = bisect.bisect_left(times, at) - 1
    while i >= 0:
        r, kind, p, q, _ = events[i]
        if kind == "level" and abs(p - price) < EPS:
            return q
        i -= 1
    return None


def simulate(bid: dict, own: tuple, paired: tuple, fraction: float, cancels: bool) -> dict:
    """The model's fill of one bid: shares and the receive µs of the print that completed it (or None).
    `own` and `paired` are (events, times) of the bid's token and of the paired token."""
    price, size = bid["price"], bid["size"]
    ahead = bid["queue"] * fraction
    level = _level_before(own[0], own[1], bid["join"], price)   # displayed size at our price (includes our bid)
    traded_since = 0.0                                          # prints at our price since the last level update
    filled, done_at = 0.0, None
    merged = [(e, False) for e in _window(own[0], own[1], bid["join"], bid["end"])]
    merged += [(e, True) for e in _window(paired[0], paired[1], bid["join"], bid["end"]) if e[1] == "trade"]
    merged.sort(key=lambda x: x[0][0])
    for (r, kind, p, q, side), is_pair in merged:
        if kind == "trade":
            if is_pair:
                if side != "BUY":
                    continue
                p = round(1 - p, 4)
            elif side != "SELL":
                continue
            if p < price - EPS:
                filled, done_at = size, r
                break
            if abs(p - price) < EPS:
                traded_since += q
                if q <= ahead:
                    ahead -= q
                else:
                    filled = min(size, filled + q - ahead)
                    ahead = 0.0
                    if filled >= size - EPS:
                        done_at = r
                        break
        elif kind == "level" and abs(p - price) < EPS:
            if cancels and level is not None and q < level:
                drop = max(0.0, level - q - traded_since)
                others = max(level - (size - filled), EPS)     # the level size not ours
                ahead = max(0.0, ahead - drop * min(1.0, ahead / others))
            level, traded_since = q, 0.0
    if filled > EPS and done_at is None:
        done_at = bid["end"]
    return {"filled": filled, "at": done_at}


def evaluate(bids: list[dict], stream: dict, pair: dict) -> list[dict]:
    indexed = {t: (ev, [e[0] for e in ev]) for t, ev in stream.items()}
    empty = ([], [])
    out = []
    for cancels in (False, True):
        for fraction in FRACTIONS:
            hit = miss = false = quiet = 0
            early, late = [], []
            for b in bids:
                other = pair.get(b["token"])
                m = simulate(b, indexed.get(b["token"], empty), indexed.get(other, empty) if other else empty,
                             fraction, cancels)
                live = b["filled"] > EPS
                model = m["filled"] > EPS
                if live and model:
                    hit += 1
                    lag = (b["seen"] - m["at"]) / 1000.0           # ms from the model fill to the poll that saw live
                    (early if lag >= 0 else late).append(lag)
                elif live:
                    miss += 1
                elif model:
                    false += 1
                else:
                    quiet += 1
            n_live = hit + miss
            out.append({"model": f"fraction {fraction:g}" + (" + cancels" if cancels else ""),
                        "fraction": fraction, "cancels": cancels,
                        "live_fills": n_live, "model_fills": hit + false, "hits": hit, "misses": miss,
                        "false_fills": false, "quiet": quiet,
                        "recall": hit / n_live if n_live else None,
                        "precision": hit / (hit + false) if hit + false else None,
                        "fill_ratio": (hit + false) / n_live if n_live else None,
                        "model_fill_before_poll_ms_median": statistics.median(early) if early else None,
                        "model_fill_after_poll": len(late)})
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--live", required=True)
    parser.add_argument("--since")
    parser.add_argument("--events", default=str(Path.home() / "polymarket-profiler" / "order_events"))
    parser.add_argument("--recorder", default=str(Path.home() / "polymarket-data"))
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    since_us = None
    if args.since:
        since_us = int(datetime.fromisoformat(args.since).replace(tzinfo=timezone.utc).timestamp() * 1e6)
    rows = report.read_events(Path(args.events), since_us, {args.live})
    bids = live_bids(rows, args.live)
    if not bids:
        raise SystemExit("no live bids found")
    stream, pair = read_stream(Path(args.recorder), bids)
    result = {"bids": len(bids), "live_fills": sum(1 for b in bids if b["filled"] > EPS),
              "bids_without_recorder_data": sum(1 for b in bids if not stream.get(b["token"])),
              "models": evaluate(bids, stream, pair)}
    if args.json:
        print(json.dumps(result, indent=1))
        return
    print(f"{result['bids']} live bids, {result['live_fills']} filled, "
          f"{result['bids_without_recorder_data']} without recorder data")
    print(f"{'model':<24} {'model fills':>11} {'hits':>5} {'misses':>6} {'false':>6} {'recall':>7} {'precision':>9} "
          f"{'fill ratio':>10} {'ms before poll':>14}")
    for m in result["models"]:
        f = lambda v, d=2: "-" if v is None else f"{v:.{d}f}"
        print(f"{m['model']:<24} {m['model_fills']:>11} {m['hits']:>5} {m['misses']:>6} {m['false_fills']:>6} "
              f"{f(m['recall']):>7} {f(m['precision']):>9} {f(m['fill_ratio']):>10} "
              f"{f(m['model_fill_before_poll_ms_median'], 0):>14}")


if __name__ == "__main__":
    main()
