"""Kraken lead comparison, as frozen in README section 3. Run once on the study period.

    .venv/bin/python server/backtesting/research/kraken-recorder/analyze.py --start 2026-11-19T00 --hours 48 \
        [--raw "./data/sources"] [--out <dir>] [--jobs 6]

Reads the raw recorder files (box receive clock): Binance spot BTCUSDT trades and perp BTCUSDT bookTicker, Kraken
PF_XBTUSD book and trades, Polymarket BTC 5m CLOB frames and meta events. Writes result.json and prints the tables.
Standard library only. No orders, no network.
"""

import argparse
import bisect
import glob
import gzip
import json
import math
import os
import random
import re
import statistics
import sys
import time
import zlib
from array import array
from collections import deque
from concurrent.futures import ProcessPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
BP = 2.7
LOOKBACK_US = 1_000_000
EPISODE_GAP_US = 5_000_000
MATCH_US = 2_000_000
PRE_US = 1_000_000
POST_US = 2_000_000
OUR_CODE_US = 12_000
DRAWS = 200
SEED = 20261118
GAP_PAD_US = 30_000_000
LARGE_USD = 15.0
TTE_MIN, TTE_MAX = 5, 295
TTE_BUCKETS = ((5, 60), (60, 180), (180, 295.000001))
BOOT = 2000
ALPHA = 0.05 / 3       # Bonferroni over K, Kt, P
SOURCES = ("K", "Kt", "P")


def log(msg):
    print(time.strftime("%H:%M:%S ") + msg, file=sys.stderr, flush=True)


def lines(path):
    """The lines of a gzip file; a file cut by a crash is read up to its last flush."""
    try:
        with gzip.open(path, "rb") as f:
            for line in f:
                yield line
    except (EOFError, zlib.error, OSError):
        return


def hour_files(root, prefix, hour):
    day = f"{hour[:4]}-{hour[4:6]}-{hour[6:8]}"
    return sorted(glob.glob(os.path.join(root, day, f"{prefix}_{hour}_*.jsonl.gz")))


# ---- loaders (one hour each, so they run in parallel) ---------------------------------------------------------------

_R = re.compile(rb'^\{"r":(\d+),')
_SPOT = re.compile(rb'^\{"r":(\d+),"d":\{"e":"trade".*?"p":"([0-9.]+)"')
_BT = re.compile(rb'^\{"r":(\d+),"d":\{.*?"b":"([0-9.]+)","B":"[0-9.]+","a":"([0-9.]+)"')
_KTRADE = re.compile(rb'"price":([0-9.]+),"qty":[0-9.]+,"ord_type"')
_PC = re.compile(rb'"asset_id":"(\d+)","price":"[^"]*","size":"[^"]*","side":"[A-Z]+","hash":"[^"]*",'
                 rb'"best_bid":"([^"]*)","best_ask":"([^"]*)"')
_LEVEL = re.compile(rb'"price":([0-9.]+),"qty":([0-9.]+)')


def load_spot(args):
    root, hour = args
    t, p = array("q"), array("d")
    for f in hour_files(root, "spot_BTCUSDT_trade", hour):
        for line in lines(f):
            m = _SPOT.match(line)
            if m:
                t.append(int(m.group(1)))
                p.append(float(m.group(2)))
    return t, p


def load_perp_mid(args):
    root, hour = args
    t, p = array("q"), array("d")
    last = None
    for f in hour_files(root, "perp_BTCUSDT_bookticker", hour):
        for line in lines(f):
            m = _BT.match(line)
            if m:
                mid = (float(m.group(2)) + float(m.group(3))) / 2
                if mid != last:
                    t.append(int(m.group(1)))
                    p.append(mid)
                    last = mid
    return t, p


def load_kraken_trades(args):
    root, hour = args
    t, p = array("q"), array("d")
    for f in hour_files(root, "kraken_PF_XBTUSD_trade", hour):
        for line in lines(f):
            r = _R.match(line)
            if r:
                for m in _KTRADE.finditer(line):
                    t.append(int(r.group(1)))
                    p.append(float(m.group(1)))
    return t, p


def load_kraken_mid(root, hours):
    """Sequential over hours: the book carries across the hour files. A snapshot resets it."""
    t, p = array("q"), array("d")
    bids, asks = {}, {}
    last = None
    for hour in hours:
        for f in hour_files(root, "kraken_PF_XBTUSD_book", hour):
            for line in lines(f):
                r = _R.match(line)
                if not r:
                    continue
                if b'"type":"snapshot"' in line:
                    bids, asks = {}, {}
                ib, ia = line.find(b'"bids":['), line.find(b'"asks":[')
                if ib < 0 or ia < 0:
                    continue
                segs = ((bids, line[ib:ia]), (asks, line[ia:])) if ib < ia else ((asks, line[ia:ib]), (bids, line[ib:]))
                for side, seg in segs:
                    for m in _LEVEL.finditer(seg):
                        price, qty = float(m.group(1)), float(m.group(2))
                        if qty == 0:
                            side.pop(price, None)
                        else:
                            side[price] = qty
                for side, rev in ((bids, True), (asks, False)):
                    if len(side) > 10:
                        for k in sorted(side, reverse=rev)[10:]:
                            del side[k]
                if bids and asks:
                    mid = (max(bids) + min(asks)) / 2
                    if mid != last:
                        t.append(int(r.group(1)))
                        p.append(mid)
                        last = mid
    return t, p


def load_pm(args):
    """Best ask per token on each change: {token: (times, asks)} for one hour of BTC 5m frames."""
    root, hour = args
    last, out = {}, {}

    def put(tok, r, ask):
        if last.get(tok) != ask:
            last[tok] = ask
            ts, xs = out.setdefault(tok, (array("q"), array("d")))
            ts.append(r)
            xs.append(ask)

    for f in hour_files(root, "clob_btc_5m", hour):
        for line in lines(f):
            r = _R.match(line)
            if not r:
                continue
            r = int(r.group(1))
            if b'"event_type":"price_change"' in line:
                for m in _PC.finditer(line):
                    a = m.group(3)
                    put(m.group(1).decode(), r, float(a) if a else 1.0)
            elif b'"event_type":"book"' in line:
                try:
                    d = json.loads(line)["d"]
                except ValueError:
                    out.setdefault("_bad_lines", 0)
                    out["_bad_lines"] += 1    # a cut line (seen in the CLOB files): its frame is skipped
                    continue
                for book in d if isinstance(d, list) else [d]:
                    asks = [float(x["price"]) for x in book.get("asks") or []]
                    put(book["asset_id"], r, min(asks) if asks else 1.0)
    return out


def load_meta(root, prefix, hours):
    """Bad intervals [a, b] (µs) from a recorder's meta events, and the Polymarket BTC 5m markets."""
    bad, markets = [], {}
    pause = None
    for hour in hours:
        for f in hour_files(root, prefix, hour):
            for line in lines(f):
                rec = json.loads(line)
                r, d = rec["r"], rec["d"]
                ev = d.get("event")
                group = d.get("group")
                if isinstance(group, str) and group != "clob_btc_5m":
                    continue                  # a gap of another Polymarket series does not touch BTC 5m
                if d.get("symbol") not in (None, "BTCUSDT", "PF_XBTUSD"):
                    continue                  # a break in another symbol's ids
                if ev == "gap" and d.get("last_frame_us"):
                    bad.append((d["last_frame_us"] - GAP_PAD_US, d.get("first_frame_us", r) + GAP_PAD_US))
                elif ev in ("disconnect", "stall", "seq_gap", "book_checksum_mismatch", "gap"):
                    bad.append((r - GAP_PAD_US, r + GAP_PAD_US))
                elif ev == "connect" and d.get("gap_since_us"):
                    bad.append((d["gap_since_us"] - GAP_PAD_US, r + GAP_PAD_US))
                elif ev == "disk_pause":
                    pause = r
                elif ev == "disk_resume" and pause is not None:
                    bad.append((pause - GAP_PAD_US, r + GAP_PAD_US))
                    pause = None
                elif ev == "market" and d.get("group") == ["btc", 5]:
                    outs = json.loads(d["outcomes"]) if isinstance(d["outcomes"], str) else d["outcomes"]
                    tok = dict(zip(outs, d["tokens"]))
                    markets[int(d["start"])] = (tok["Up"], tok["Down"])
    return bad, markets


# ---- signals ----------------------------------------------------------------------------------------------------------

def crossings(ts, px, bp=BP, lookback=LOOKBACK_US):
    """Each tick 2.7 bp or more above the min (U) or under the max (D) of the earlier ticks received in the
    `lookback` before it. Returns [(t, dir, ref)]."""
    out = []
    lows, highs = deque(), deque()
    for i in range(len(ts)):
        t, p = ts[i], px[i]
        while lows and ts[lows[0]] < t - lookback:
            lows.popleft()
        while highs and ts[highs[0]] < t - lookback:
            highs.popleft()
        if lows and (p / px[lows[0]] - 1) * 1e4 >= bp - 1e-9:
            out.append((t, "U", px[lows[0]]))
        if highs and (1 - p / px[highs[0]]) * 1e4 >= bp - 1e-9:
            out.append((t, "D", px[highs[0]]))
        while lows and px[lows[-1]] >= p:
            lows.pop()
        lows.append(i)
        while highs and px[highs[-1]] <= p:
            highs.pop()
        highs.append(i)
    return out


def episodes(cross):
    """Crossings with no crossing of the same direction in the EPISODE_GAP_US before them."""
    last, out = {}, []
    for t, d, ref in cross:
        prev = last.get(d)
        if prev is None or t - prev > EPISODE_GAP_US:
            out.append((t, d, ref))
        last[d] = t
    return out


# ---- helpers -----------------------------------------------------------------------------------------------------------

def q(xs, p):
    xs = sorted(xs)
    if not xs:
        return None
    return xs[min(len(xs) - 1, max(0, int(round(p * (len(xs) - 1)))))]


def qs(xs):
    return {"n": len(xs), "p10": q(xs, .1), "p50": q(xs, .5), "p90": q(xs, .9)}


def last_at(ts, xs, t):
    i = bisect.bisect_right(ts, t) - 1
    return xs[i] if i >= 0 else None


class Ctx:
    def __init__(self, series, pm, markets, bad, cancel_us):
        self.s, self.pm, self.markets, self.cancel_us = series, pm, markets, cancel_us
        self.bad = sorted(bad)
        self.bad_start = [a for a, _ in self.bad]
        self.bad_maxend = []
        m = -1
        for _, b in self.bad:
            m = max(m, b)
            self.bad_maxend.append(m)

    def is_bad(self, t):
        i = bisect.bisect_right(self.bad_start, t) - 1
        return i >= 0 and self.bad_maxend[i] >= t

    def market(self, t):
        start = (t // 1_000_000) // 300 * 300
        toks = self.markets.get(start)
        if toks is None:
            return None
        tte = start + 300 - t / 1e6
        if not TTE_MIN <= tte <= TTE_MAX:
            return None
        return toks, tte

    def first_rise(self, token, t):
        """First receive time in (t - PRE, t + POST] with the token's best ask above its ask at t - PRE."""
        ts, xs = self.pm.get(token, (None, None))
        if ts is None:
            return None, None
        a0 = last_at(ts, xs, t - PRE_US)
        if a0 is None:
            return None, None
        i = bisect.bisect_right(ts, t - PRE_US)
        while i < len(ts) and ts[i] <= t + POST_US:
            if xs[i] > a0 + 1e-9:
                return a0, ts[i]
            i += 1
        return a0, None


def match_first(eps_t, eps_d, t, d):
    """The first episode of direction d in [t - MATCH, t + MATCH], or None."""
    i = bisect.bisect_left(eps_t, t - MATCH_US)
    while i < len(eps_t) and eps_t[i] <= t + MATCH_US:
        if eps_d[i] == d:
            return eps_t[i]
        i += 1
    return None


def boot_ci(groups, stat, alpha=ALPHA, n=BOOT, seed=SEED):
    """Hour-clustered bootstrap: groups = {hour: data}; stat(list of data) -> value."""
    keys = sorted(groups)
    rng = random.Random(seed)
    vals = []
    for _ in range(n):
        v = stat([groups[keys[rng.randrange(len(keys))]] for _ in keys])
        if v is not None:
            vals.append(v)
    vals.sort()
    if not vals:
        return None, None
    return vals[int(alpha / 2 * (len(vals) - 1))], vals[int((1 - alpha / 2) * (len(vals) - 1))]


def realized_vol(spot_t, spot_p, t0, t1):
    """1 s close prices, then the std of the 60 log returns before each second: {second: vol}."""
    secs = range(t0 // 1_000_000, t1 // 1_000_000 + 1)
    closes, out = {}, {}
    j, n = 0, len(spot_t)
    last = None
    for s in secs:
        end = (s + 1) * 1_000_000
        while j < n and spot_t[j] < end:
            last = spot_p[j]
            j += 1
        closes[s] = last
    for s in secs:
        rets = []
        for k in range(s - 60, s):
            a, b = closes.get(k - 1), closes.get(k)
            if a and b:
                rets.append(math.log(b / a))
        out[s] = statistics.pstdev(rets) if len(rets) > 30 else None
    return out


# ---- main -------------------------------------------------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--start", required=True, help="first UTC hour, YYYY-MM-DDTHH")
    ap.add_argument("--hours", type=int, required=True)
    ap.add_argument("--raw", default="./data/sources", help="folder with <recorder>/raw/<day>/")
    ap.add_argument("--box-layout", action="store_true",
                    help="--raw is the box home: ~/binance-data, ~/kraken-data, ~/polymarket-data")
    ap.add_argument("--out", default=os.path.join(HERE, "results"))
    ap.add_argument("--jobs", type=int, default=6)
    args = ap.parse_args()

    if args.box_layout:
        roots = {k: os.path.join(args.raw, f"{k}-data") for k in ("binance", "kraken", "polymarket")}
    else:
        roots = {k: os.path.join(args.raw, f"{k}-recorder", "raw") for k in ("binance", "kraken", "polymarket")}
    t0 = int(time.mktime(time.strptime(args.start, "%Y-%m-%dT%H"))) - time.timezone
    # one hour on each side for the 1 s windows and the matches at the edges; signals count only inside the period
    hours = [time.strftime("%Y%m%dT%H", time.gmtime(t0 + 3600 * k)) for k in range(-1, args.hours + 1)]
    period = (t0 * 1_000_000, (t0 + 3600 * args.hours) * 1_000_000)

    cd = json.load(open(os.path.join(HERE, "cancel_delays_20261116.json")))["rows"]
    cancel_main = [int(r["cancel_send_to_cancellation_recv_ms"] * 1000) for r in cd
                   if r["cancel_send_to_cancellation_recv_ms"] is not None]
    cancel_book = [int(r["cancel_send_to_book_removed_recv_ms"] * 1000) for r in cd
                   if r["cancel_send_to_book_removed_recv_ms"] is not None]
    placement_ms = [r["post_send_to_placement_recv_ms"] for r in cd if r["post_send_to_placement_recv_ms"] is not None]

    def cat(parts):
        t, p = array("q"), array("d")
        for a, b in parts:
            t.extend(a)
            p.extend(b)
        return t, p

    log(f"loading {len(hours)} hours")
    with ProcessPoolExecutor(args.jobs) as ex:
        hr = [(roots["binance"], h) for h in hours]
        spot = ex.map(load_spot, hr)
        perp = ex.map(load_perp_mid, hr)
        ktr = ex.map(load_kraken_trades, [(roots["kraken"], h) for h in hours])
        pmf = ex.map(load_pm, [(roots["polymarket"], h) for h in hours])
        kmid_f = ex.submit(load_kraken_mid, roots["kraken"], hours)
        series = {"B": cat(spot), "P": cat(perp), "Kt": cat(ktr)}
        pm = {}
        bad_pm_lines = 0
        for part in pmf:
            bad_pm_lines += part.pop("_bad_lines", 0)
            for tok, (ts, xs) in part.items():
                a, b = pm.setdefault(tok, (array("q"), array("d")))
                a.extend(ts)
                b.extend(xs)
        series["K"] = kmid_f.result()
    log(f"Polymarket book lines that do not parse: {bad_pm_lines}")
    log("loaded: " + ", ".join(f"{k} {len(v[0])}" for k, v in series.items()) + f", pm tokens {len(pm)}")

    bad, markets = [], {}
    for rec, prefix in (("binance", "meta_events"), ("kraken", "meta_events"), ("polymarket", "meta_events")):
        b, m = load_meta(roots[rec], prefix, hours)
        bad += b
        markets.update(m)
    # a source with no data in an hour: the whole hour is bad
    for name, (ts, _) in series.items():
        for h in range(args.hours):
            a, b = period[0] + h * 3_600_000_000, period[0] + (h + 1) * 3_600_000_000
            i = bisect.bisect_left(ts, a)
            if i >= len(ts) or ts[i] >= b:
                bad.append((a, b))
    ctx = Ctx(series, pm, markets, bad, cancel_main)

    eps = {}
    for name, (ts, px) in series.items():
        e = episodes(crossings(ts, px))
        eps[name] = ([t for t, _, _ in e], [d for _, d, _ in e], [r for _, _, r in e])
    log("episodes: " + ", ".join(f"{k} {len(v[0])}" for k, v in eps.items()))

    spot_t, spot_p = series["B"]
    rng = random.Random(SEED)

    # (a) and (b): over the B episodes
    rows = []
    for t, d, ref in zip(*eps["B"]):
        if not period[0] <= t < period[1] or ctx.is_bad(t):
            continue
        mk = ctx.market(t)
        if mk is None:
            continue
        (up, down), tte = mk
        p2 = last_at(spot_t, spot_p, t + 2_000_000)
        large = p2 is not None and abs(p2 - ref) > LARGE_USD
        row = {"t": t, "hour": t // 3_600_000_000, "dir": d, "tte": tte, "large": large}
        for s in SOURCES:
            m = match_first(eps[s][0], eps[s][1], t, d)
            row[s] = m
        a0, tp = ctx.first_rise(up if d == "U" else down, t)
        row["a0"], row["tp"] = a0, tp
        if tp is not None:
            draws = [rng.choice(cancel_main) for _ in range(DRAWS)]
            draws_b = [rng.choice(cancel_book) for _ in range(DRAWS)]
            for s in SOURCES + ("B",):
                ts_ = t if s == "B" else row[s]
                if ts_ is None:
                    row[f"win_{s}"] = row[f"winbook_{s}"] = 0.0
                else:
                    row[f"win_{s}"] = sum(ts_ + OUR_CODE_US + x < tp for x in draws) / DRAWS
                    row[f"winbook_{s}"] = sum(ts_ + OUR_CODE_US + x < tp for x in draws_b) / DRAWS
            row["tp_minus_b_ms"] = (tp - t) / 1000
        rows.append(row)

    res = {"period": {"start": args.start, "hours": args.hours}, "n_B_episodes": len(rows), "pm_bad_book_lines": bad_pm_lines,
           "bad_minutes": round(sum(min(b, period[1]) - max(a, period[0]) for a, b in merge(bad)
                                    if b > period[0] and a < period[1]) / 6e7, 1),
           "cancel_draw_ms": qs([x / 1000 for x in cancel_main]), "lead": {}, "race": {}, "false_alarms": {}}

    for s in SOURCES:
        for label, sel in (("all", rows), ("large", [r for r in rows if r["large"]])):
            leads = [(r["t"] - r[s]) / 1000 for r in sel if r[s] is not None]
            groups = {}
            for r in sel:
                if r[s] is not None:
                    groups.setdefault(r["hour"], []).append((r["t"] - r[s]) / 1000)
            lo, hi = boot_ci(groups, lambda gs: q([x for g in gs for x in g], .5)) if groups else (None, None)
            res["lead"][f"{s}_{label}"] = {**qs(leads), "n_B": len(sel),
                                           "matched_share": round(len(leads) / len(sel), 4) if sel else None,
                                           "p50_ci": [lo, hi]}

    pulled = [r for r in rows if r["tp"] is not None]
    res["race"]["n_with_pull"] = len(pulled)
    res["race"]["n_no_pull"] = len(rows) - len(pulled)
    res["race"]["pull_after_B_ms"] = qs([r["tp_minus_b_ms"] for r in pulled])
    for label, sel in (("all", pulled), ("large", [r for r in pulled if r["large"]])):
        out = {"n": len(sel)}
        for s in SOURCES + ("B",):
            out[f"win_{s}"] = round(statistics.fmean(r[f"win_{s}"] for r in sel), 4) if sel else None
            out[f"winbook_{s}"] = round(statistics.fmean(r[f"winbook_{s}"] for r in sel), 4) if sel else None
        for s in SOURCES:
            groups = {}
            for r in sel:
                groups.setdefault(r["hour"], []).append(r[f"win_{s}"] - r["win_B"])
            out[f"diff_{s}_minus_B"] = round(statistics.fmean(r[f"win_{s}"] - r["win_B"] for r in sel), 4) if sel else None
            out[f"diff_{s}_ci"] = list(boot_ci(groups, lambda gs: _mean([x for g in gs for x in g]))) if groups else None
        res["race"][label] = out

    # (c) false alarms, with the matched control
    vol = realized_vol(spot_t, spot_p, period[0], period[1])
    vols = sorted(v for v in vol.values() if v is not None)
    cuts = (q(vols, 1 / 3), q(vols, 2 / 3)) if vols else (0, 0)
    terc = lambda v: None if v is None else (0 if v <= cuts[0] else 1 if v <= cuts[1] else 2)
    bucket = lambda tte: next(i for i, (a, b) in enumerate(TTE_BUCKETS) if a <= tte < b)
    good_hours = [h for h in range(period[0] // 3_600_000_000, period[1] // 3_600_000_000)]
    for s in SOURCES:
        n = conf = false = rise = 0
        crise = cn = 0
        per_hour = {}
        for t, d in zip(eps[s][0], eps[s][1]):
            if not period[0] <= t < period[1] or ctx.is_bad(t):
                continue
            mk = ctx.market(t)
            if mk is None:
                continue
            (up, down), tte = mk
            tok = up if d == "U" else down
            n += 1
            b_match = match_first(eps["B"][0], eps["B"][1], t, d)
            _, tp = ctx.first_rise(tok, t)
            rise += tp is not None
            ok = b_match is not None or tp is not None
            conf += ok
            false += not ok
            h = t // 3_600_000_000
            per_hour.setdefault(h, [0, 0])
            per_hour[h][0 if ok else 1] += 1
            want = (bucket(tte), terc(vol.get(t // 1_000_000)))
            hs = h * 3_600_000_000
            got = 0
            for _ in range(400):
                if got == 5:
                    break
                c = rng.randrange(hs, hs + 3_600_000_000)
                if ctx.is_bad(c):
                    continue
                cm = ctx.market(c)
                if cm is None:
                    continue
                (cu, cdn), ctte = cm
                if (bucket(ctte), terc(vol.get(c // 1_000_000))) != want:
                    continue
                _, ctp = ctx.first_rise(cu if d == "U" else cdn, c)
                crise += ctp is not None
                cn += 1
                got += 1
        valid_hours = len([h for h in good_hours]) - res["bad_minutes"] / 60
        lost_ms = q(placement_ms, .5) + OUR_CODE_US / 1000 + q([x / 1000 for x in cancel_main], .5)
        res["false_alarms"][s] = {
            "episodes": n, "per_hour": round(n / valid_hours, 2) if valid_hours > 0 else None,
            "confirmed": conf, "false": false, "false_share": round(false / n, 4) if n else None,
            "false_per_hour": round(false / valid_hours, 2) if valid_hours > 0 else None,
            "confirmed_per_hour": round(conf / valid_hours, 2) if valid_hours > 0 else None,
            "ask_rise_rate_after_signal": round(rise / n, 4) if n else None,
            "ask_rise_rate_control": round(crise / cn, 4) if cn else None, "control_n": cn,
            "book_time_lost_per_false_ms": round(lost_ms, 1),
            "book_seconds_lost_per_hour": round(false / valid_hours * lost_ms / 1000, 2) if valid_hours > 0 else None,
        }

    # pass rule (README 3.4), for K
    lk, rk, fk = res["lead"]["K_all"], res["race"]["all"], res["false_alarms"]["K"]
    res["pass"] = {
        "1_lead": bool(lk["p50"] is not None and lk["p50"] >= 50 and lk["p50_ci"][0] is not None and lk["p50_ci"][0] > 0),
        "2_race": bool(rk.get("diff_K_minus_B") is not None and rk["diff_K_minus_B"] >= 0.10
                       and rk["diff_K_ci"] and rk["diff_K_ci"][0] is not None and rk["diff_K_ci"][0] > 0),
        "3_false": bool(fk["false_per_hour"] is not None and fk["confirmed_per_hour"]
                        and fk["false_per_hour"] <= 2 * fk["confirmed_per_hour"]),
    }
    res["pass"]["all"] = all(res["pass"].values())

    os.makedirs(args.out, exist_ok=True)
    path = os.path.join(args.out, f"result_{args.start.replace(':', '')}_{args.hours}h.json")
    with open(path, "w") as f:
        json.dump(res, f, indent=1, default=str)
    print(json.dumps(res, indent=1, default=str))
    log(f"written {path}")


def _mean(xs):
    return statistics.fmean(xs) if xs else None


def merge(iv):
    out = []
    for a, b in sorted(iv):
        if out and a <= out[-1][1]:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return out


if __name__ == "__main__":
    main()
