"""Phase 2: maker labels on the box recorder (BTC 5m, both tokens, box receive clock).

Every second t of each market's window (start to end - 10 s), for the Up and the Down token: a virtual 5-share bid
at the best bid, posted at t (it is live at the exchange from t + 12 ms) and cancelled at t + 1 s. Its fill is
simulated with the lock-delay queue model calibrated on the Oct 28 live probe (queue_model.py: back of the queue,
pro-rata cancels ahead, 50% of takers not held, else a draw of our live holds), DRAWS draws per row.
Labels per row: p_fill (share of draws that fill) and, over the filled draws, the markout of a BUY at our price in
cents at 0 (the mid at the fill), 1, 5, 30, 60 s and settlement, rebate 0.2 x 0.07 x p x (1 - p) included.
Rows with a best bid outside [0.05, 0.95] are skipped.

Run on the Mac (SanDisk data):
  server/.venv/bin/python server/backtesting/research/ml-maker-protect/phase2_labels.py [--days 2026-10-25 ...]\nOne process, one pass in time order; memory stays at a few minutes of book data (a day in memory per worker\nshut the Mac down on 2026-11-01).
Out: ./data/research/ml-maker-protect/labels/<day>.parquet
"""
from __future__ import annotations

import argparse
import bisect
import glob
import gzip
import importlib.util
import json
import random
import zlib
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

HERE = Path(__file__).resolve().parent
RECORDER = Path("./data/sources/polymarket-recorder/raw")
OUT = Path("./data/research/ml-maker-protect/labels")
P_UNHELD, FRACTION, CANCELS, DRAWS = 0.5, 1.0, True, 4
SHARES = 5.0
HORIZONS = (0, 1, 5, 30, 60)
NEAR_TOP = 0.02            # bid levels kept: within 2c under the best bid at the time of the change
REBATE = 0.2 * 0.07


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


qm = _load("queue_model", HERE / "queue_model.py")


def _lines(path):
    try:
        with gzip.open(path, "rt", encoding="utf-8", errors="replace") as fh:
            for raw in fh:
                try:
                    yield json.loads(raw)
                except ValueError:
                    continue
    except (OSError, EOFError):
        return


class Buffer:
    """A rolling window of the recorder stream: tops, near-top bid levels and prints, in receive order."""

    def __init__(self):
        self.tops = defaultdict(list)         # token -> (r, best bid, best ask)
        self.levels = defaultdict(list)       # (token, price) -> (r, size)
        self.trades = defaultdict(list)       # token -> (r, price, size, side)
        self.last_r = 0

    def add(self, line: dict) -> None:
        r = int(line.get("r") or 0)
        self.last_r = max(self.last_r, r)
        frames = line.get("d")
        if isinstance(frames, str):
            try:
                frames = json.loads(frames)
            except ValueError:
                return
        for f in frames if isinstance(frames, list) else [frames]:
            if not isinstance(f, dict):
                continue
            kind = f.get("event_type")
            if kind == "price_change":
                for ch in f.get("price_changes") or []:
                    if ch.get("best_bid") is None:
                        continue
                    tok = str(ch.get("asset_id"))
                    bb, ba = float(ch["best_bid"]), float(ch["best_ask"])
                    self.tops[tok].append((r, bb, ba))
                    p = round(float(ch["price"]), 4)
                    if str(ch.get("side")).upper() == "BUY" and p >= bb - NEAR_TOP - 1e-9:
                        self.levels[(tok, p)].append((r, float(ch["size"])))
            elif kind == "book":
                tok = str(f.get("asset_id"))
                bids = [(round(float(l["price"]), 4), float(l["size"])) for l in f.get("bids") or []]
                asks = [float(l["price"]) for l in f.get("asks") or []]
                bb = max((p for p, _ in bids), default=0.0)
                self.tops[tok].append((r, bb, min(asks, default=1.0)))
                for p, q in bids:
                    if p >= bb - NEAR_TOP - 1e-9:
                        self.levels[(tok, p)].append((r, q))
            elif kind == "last_trade_price":
                self.trades[str(f.get("asset_id"))].append(
                    (r, float(f["price"]), float(f.get("size") or 0), str(f.get("side") or "").upper()))

    def trim(self, keep_from: int) -> None:
        """Drop rows before keep_from, but keep the last top and the last size of each level before it."""
        for d, keep_last in ((self.tops, True), (self.levels, True), (self.trades, False)):
            for k in list(d):
                v = d[k]
                v.sort()
                i = bisect.bisect_left(v, (keep_from,))
                if keep_last and i > 0:
                    i -= 1
                d[k] = v[i:]
                if not d[k]:
                    del d[k]


def market_rows(m: dict, buf: Buffer) -> list[dict]:
    max_hold = qm.HOLDS_US[-1] + qm.FEED_US + 50_000
    idx = {}

    def series(d, key):
        if key not in idx:
            v = sorted(d.get(key, []))
            idx[key] = ([x[0] for x in v], v)
        return idx[key]

    def top_at(tok, t):
        times, v = series_top(tok)
        i = bisect.bisect_right(times, t) - 1
        return v[i] if i >= 0 else None

    def series_top(tok):
        key = ("top", tok)
        if key not in idx:
            v = sorted(buf.tops.get(tok, []))
            idx[key] = ([x[0] for x in v], v)
        return idx[key]

    def mid_at(tok, t):
        x = top_at(tok, t)
        return None if x is None else (x[1] + x[2]) / 2

    def trades_of(tok):
        key = ("trd", tok)
        if key not in idx:
            v = sorted(buf.trades.get(tok, []))
            idx[key] = ([x[0] for x in v], v)
        return idx[key]

    def count_in(times, lo, hi):
        return bisect.bisect_right(times, hi) - bisect.bisect_right(times, lo)

    def activity(tok, other, t, lv):
        """Polymarket activity as of t (all from rows received at or before t): book changes in the last 500 ms
        (both tokens: the taker hold is longer on a quiet book), the age of the last book change, prints in the
        last 5 s, the size sold into the bids of our token in the last 1 s (a SELL of our token or a BUY of the
        other) and bought, and the change of the size at our price over the last 1 s."""
        ot, _ = series_top(tok)
        oo, _ = series_top(other)
        tt, tv = trades_of(tok)
        pt, pv = trades_of(other)
        i = bisect.bisect_right(ot, t) - 1
        sold = bought = 0.0
        for x in tv[bisect.bisect_right(tt, t - 1_000_000):bisect.bisect_right(tt, t)]:
            sold += x[2] if x[3] == "SELL" else 0.0
            bought += x[2] if x[3] == "BUY" else 0.0
        for x in pv[bisect.bisect_right(pt, t - 1_000_000):bisect.bisect_right(pt, t)]:
            sold += x[2] if x[3] == "BUY" else 0.0
            bought += x[2] if x[3] == "SELL" else 0.0
        j = bisect.bisect_right(lv[0], t - 1_000_000) - 1
        return {"n_chg_500": count_in(ot, t - 500_000, t) + count_in(oo, t - 500_000, t),
                "age_book_ms": (t - ot[i]) / 1000 if i >= 0 else None,
                "n_trades_5s": count_in(tt, t - 5_000_000, t) + count_in(pt, t - 5_000_000, t),
                "sold_1s": sold, "bought_1s": bought,
                "q_chg_1s": None if j < 0 else lv[1][bisect.bisect_right(lv[0], t) - 1][1] - lv[1][j][1]}

    rows = []
    for side, tok, other in (("up", m["up"], m["down"]), ("down", m["down"], m["up"])):
        if not buf.tops.get(tok):
            continue
        end_us = m["end"] * 1_000_000
        m_end = mid_at(tok, end_us)
        settle = None if m_end is None or 0.2 < m_end < 0.8 else float(m_end >= 0.5)
        for s in range(m["start"], m["end"] - 10):
            t = s * 1_000_000
            top = top_at(tok, t)
            if top is None or not 0.05 <= top[1] <= 0.95 or top[2] <= top[1]:
                continue
            price = round(top[1], 4)
            lv = series(buf.levels, (tok, price))
            i = bisect.bisect_right(lv[0], t) - 1
            queue = lv[1][i][1] if i >= 0 else None
            if not queue:
                continue
            bid = {"price": price, "size": SHARES, "queue": queue, "join": t + 2 * qm.ONE_WAY_US, "end": t + 1_000_000}
            lo, hi = t, bid["end"] + max_hold
            times, v = trades_of(tok)
            a, b = bisect.bisect_left(times, lo - 200_000), bisect.bisect_right(times, hi)
            own = [(x[0], "trade", x[1], x[2], x[3]) for x in v[a:b]]
            a, b = bisect.bisect_left(lv[0], lo - 120_000_000), bisect.bisect_right(lv[0], hi)
            own += [(x[0], "level", price, x[1], "BUY") for x in lv[1][a:b]]
            own.sort(key=lambda e: e[0])
            times, v = trades_of(other)
            a, b = bisect.bisect_left(times, lo - 200_000), bisect.bisect_right(times, hi)
            paired = [(x[0], "trade", x[1], x[2], x[3]) for x in v[a:b]]
            own_t = (own, [e[0] for e in own])
            pair_t = (paired, [e[0] for e in paired])
            rng = random.Random(zlib.crc32(f"{tok}{s}".encode()))
            fills = []
            for _ in range(DRAWS):
                sim = qm.simulate(bid, own_t, pair_t, FRACTION, CANCELS, P_UNHELD, rng)
                if sim["filled"] > 1e-9 and sim["at"] is not None:
                    fills.append(sim["at"])
            row = {"slug": m["slug"], "token": tok, "side": side, "t_us": t, "tte_s": m["end"] - s,
                   "bid": price, "ask": top[2], "queue": queue, "p_fill": len(fills) / DRAWS, "settle": settle}
            row.update(activity(tok, other, t, lv))
            rebate = REBATE * price * (1 - price) * 100
            for h in HORIZONS:
                vals = [mid_at(tok, at + h * 1_000_000) for at in fills]
                vals = [(x - price) * 100 + rebate for x in vals if x is not None]
                row[f"mk{h}"] = sum(vals) / len(vals) if vals else None
            row["mk_settle"] = None if settle is None or not fills else (settle - price) * 100 + rebate
            row["fill_lag_ms"] = (sum(fills) / len(fills) - t) / 1000 if fills else None
            rows.append(row)
    return rows


AFTER_END_US = 75_000_000      # data needed after a window's end: the 60 s markout of a fill up to ~6 s after the end
BEFORE_START_US = 130_000_000  # data kept before a window's start: the level size lookback (120 s)


def build(days: list[str]) -> None:
    """One pass over the recorder files of `days` in time order; a market is labelled as soon as the stream is
    AFTER_END_US past its end, then the buffer is trimmed. Memory stays at a few minutes of book data.
    Rows go to <day of the window start>.parquet, written when that day's markets are all done."""
    OUT.mkdir(parents=True, exist_ok=True)
    buf, markets, done = Buffer(), {}, set()
    out = defaultdict(list)
    files = []
    for day in days:
        metas = {Path(p).name.split("_")[2]: p for p in glob.glob(str(RECORDER / day / "meta_events_*.jsonl.gz"))}
        for p in sorted(glob.glob(str(RECORDER / day / "clob_btc_5m_*.jsonl.gz"))):
            files.append((Path(p).name.split("_")[3], p, metas.get(Path(p).name.split("_")[3])))

    def flush(final=False):
        ready = [m for k, m in markets.items() if k not in done and
                 (final or m["end"] * 1_000_000 + AFTER_END_US <= buf.last_r)]
        for m in sorted(ready, key=lambda m: m["start"]):
            day = datetime.fromtimestamp(m["start"], timezone.utc).strftime("%Y-%m-%d")
            out[day].extend(market_rows(m, buf))
            done.add(m["slug"])
        pending = [m["start"] for k, m in markets.items() if k not in done]
        keep_from = (min(pending) * 1_000_000 - BEFORE_START_US) if pending else buf.last_r - BEFORE_START_US
        buf.trim(min(keep_from, buf.last_r - BEFORE_START_US))

    def write(day):
        if out.get(day):
            df = pd.DataFrame(out.pop(day))
            df.to_parquet(OUT / f"{day}.parquet", index=False)
            print(f"{day}: {len(df)} rows, {df['slug'].nunique()} markets, fill rate {df['p_fill'].mean():.3f}",
                  flush=True)

    current_day = None
    for hour, path, meta in files:
        if meta:
            for line in _lines(meta):
                d = line.get("d") or {}
                if d.get("event") == "market" and len(d.get("tokens") or []) == 2 and d["slug"] not in markets:
                    markets[d["slug"]] = {"slug": d["slug"], "up": str(d["tokens"][0]), "down": str(d["tokens"][1]),
                                          "start": int(d["start"]), "end": int(d["start"]) + int(d.get("step") or 300)}
        n = 0
        for line in _lines(path):
            buf.add(line)
            n += 1
            if n % 200_000 == 0:
                flush()
        flush()
        day = f"{hour[:4]}-{hour[4:6]}-{hour[6:8]}"
        if current_day and day != current_day:
            write(current_day)
        current_day = day
    flush(final=True)
    for day in list(out):
        write(day)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--days", nargs="*")
    args = p.parse_args()
    build(args.days or sorted(Path(x).name for x in glob.glob(str(RECORDER / "2026-*"))))


if __name__ == "__main__":
    main()
