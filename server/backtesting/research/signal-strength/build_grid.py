"""Build the 100 ms feature grid of one coin and one UTC day for the signal strength study.

    server/.venv/bin/python server/backtesting/research/signal-strength/build_grid.py --coin btc --day 2026-10-12
        [--pm pmdata|recorder] [--out "./data/research/signal-strength/grid"]

Plan: docs/research/strategy-lab/signal_strength_plan_2026-10-31.md. Every time is on the box receive clock (µs):
the Binance recorder's "r", our Polymarket recorder's local_timestamp, or PMData's local_timestamp + PMDATA_OFFSET_US.
Chainlink is PMData's direct Data Streams feed at its receive time. A row only uses data received at or before t.

Output: <out>/<pm>/<coin>/<day>.parquet, one row per market and 100 ms step from start + 5 s to end - 5 s.
Columns: market start S, t (µs), tau (s to the end), the Up book (mid, spread, L1 sizes), future mids at the target
horizons, the outcome, and the features of the plan (all in cents of model fair value, except `delta_bp`).
"""
from __future__ import annotations

import argparse
import glob
import gzip
import math
import os
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow.parquet as pq
from scipy.special import ndtr
from sortedcontainers import SortedDict

try:
    import orjson
    loads = orjson.loads
except ImportError:      # pragma: no cover
    import json
    loads = json.loads

VOLUME = Path("./data")
PMDATA = VOLUME / "sources/pmdata"
RECORDER_PM = VOLUME / "sources/polymarket-recorder/pmdata"
BINANCE = VOLUME / "sources/binance-recorder/raw"
COINBASE = VOLUME / "sources/coinbase-recorder/raw"
OUT = VOLUME / "research/signal-strength/grid"

PMDATA_OFFSET_US = 5_000          # PMData receives Polymarket frames ~5 ms before the box (median, Oct 29)
STEP_US = 100_000
EDGE_S = 5                        # rows from start + 5 s to end - 5 s
WINDOW_S = 300
HORIZONS = (0.25, 0.5, 1, 2, 5, 10)
LOOKBACKS = (0.25, 0.5, 1, 2, 5)
TWAP_N = 60                       # settlement: TWAP of the 60 Chainlink seconds E-60 .. E-1 against the TWAP at S
SIGMA_S = 300
CHAINLINK_LAG_US = 750_000        # a Chainlink report of second u matches the exchange price at u - 0.75 s
BOOK_BAND = 0.02                  # keep Binance levels within 2% of the mid
PAIR = {"btc": "BTCUSD", "eth": "ETHUSD", "sol": "SOLUSD"}
SYMBOL = {"btc": "BTCUSDT", "eth": "ETHUSDT", "sol": "SOLUSDT"}
PRODUCT = {"btc": "BTC-USD", "eth": "ETH-USD", "sol": "SOL-USD"}


def us(ts) -> np.ndarray:
    return pd.to_datetime(ts).values.astype("datetime64[us]").astype(np.int64)


def day_start_us(day: date) -> int:
    return int(datetime(day.year, day.month, day.day, tzinfo=timezone.utc).timestamp() * 1e6)


# ---- Polymarket --------------------------------------------------------------------------------------------------

def pm_markets(coin: str, day: date, source: str):
    root = PMDATA if source == "pmdata" else RECORDER_PM
    offset = PMDATA_OFFSET_US if source == "pmdata" else 0
    l2 = sorted(glob.glob(str(root / f"polymarket/l2/{coin}/5m/{day}/*.parquet")))
    for path in l2:
        slug = os.path.basename(path)[:-8]
        S = int(slug.rsplit("-", 1)[1])
        df = pq.read_table(path, columns=["local_timestamp", "event_type", "bid_prices", "bid_sizes", "ask_prices",
                                          "ask_sizes", "pc_price", "pc_size", "pc_side", "winning_outcome"]).to_pandas()
        trades = root / f"polymarket/trades/{coin}/5m/{day}/{slug}.parquet"
        tr = pq.read_table(trades).to_pandas() if trades.exists() else None
        yield S, book_series(df, offset), outcome_of(df), trade_flow(tr, offset)


def outcome_of(df):
    w = df.loc[df.event_type == "market_resolved", "winning_outcome"]
    if w.empty:
        return np.nan
    return 1.0 if w.iloc[-1] == "yes" else 0.0


def book_series(df: pd.DataFrame, offset: int):
    """Up book after each frame: (t, best bid, best ask, bid size, ask size), from book snapshots + price changes."""
    t = us(df.local_timestamp) + offset
    ev = df.event_type.values
    bids: dict = {}
    asks: dict = {}
    out = []
    bp, bs, ap, as_ = df.bid_prices.values, df.bid_sizes.values, df.ask_prices.values, df.ask_sizes.values
    pcp, pcs, pcd = df.pc_price.values, df.pc_size.values, df.pc_side.values
    for i in range(len(df)):
        e = ev[i]
        if e == "book":
            bids = {float(p): float(s) for p, s in zip(bp[i], bs[i])}
            asks = {float(p): float(s) for p, s in zip(ap[i], as_[i])}
        elif e == "price_change":
            side = bids if pcd[i] == "BUY" else asks
            p, s = float(pcp[i]), float(pcs[i])
            if s > 0:
                side[p] = s
            else:
                side.pop(p, None)
        else:
            continue
        if not bids or not asks:
            continue
        b = max(bids)
        a = min(asks)
        out.append((t[i], b, a, bids[b], asks[a]))
    if not out:
        return None
    arr = np.array(out)
    # keep the last state per receive time
    keep = np.r_[arr[1:, 0] != arr[:-1, 0], True]
    return arr[keep]


def trade_flow(tr, offset):
    """(t, cumulative Up taker flow in shares): + for a taker buy of Up or a taker sell of Down."""
    if tr is None or tr.empty:
        return None
    t = us(tr.local_timestamp) + offset
    up = tr.outcome.values == "yes"
    buy = tr.side.values == "BUY"
    sign = np.where(up == buy, 1.0, -1.0)
    o = np.argsort(t, kind="stable")
    return np.c_[t[o], np.cumsum((sign * tr["size"].values.astype(float))[o])]


# ---- Binance -----------------------------------------------------------------------------------------------------

def binance_files(market: str, symbol: str, kind: str, day: date):
    files = sorted(glob.glob(str(BINANCE / str(day) / f"{market}_{symbol}_{kind}_*.jsonl.gz")))
    nxt = sorted(glob.glob(str(BINANCE / str(day + timedelta(days=1)) / f"{market}_{symbol}_{kind}_*T00_*.jsonl.gz")))
    return files + nxt


def read_lines(paths):
    for p in paths:
        try:
            with gzip.open(p, "rb") as fh:
                for line in fh:
                    try:
                        yield loads(line)
                    except ValueError:
                        continue
        except (EOFError, OSError):
            continue


def binance_trades(market, symbol, day):
    """(r, price, cumulative signed notional): + when the buyer is the taker (m false)."""
    rows = []
    for o in read_lines(binance_files(market, symbol, "trade", day)):
        d = o["d"]
        if market == "perp" and (d.get("X") != "MARKET"):
            continue
        p = float(d["p"])
        if p <= 0:
            continue
        q = float(d["q"]) * p
        rows.append((o["r"], p, -q if d["m"] else q))
    a = np.array(rows)
    a = a[np.argsort(a[:, 0], kind="stable")]
    a[:, 2] = np.cumsum(a[:, 2])
    return a


def _levels_into(book: SortedDict, levels, lo, hi):
    for lv in levels:
        try:
            p = float(lv[0])
            q = float(lv[1])
        except (ValueError, TypeError, IndexError):      # a few recorder lines are garbled (2026-10-09, 10-18)
            continue
        if p < lo or p > hi:
            continue
        if q == 0.0:
            book.pop(p, None)
        else:
            book[p] = q


def _features(bids: SortedDict, asks: SortedDict):
    nb, na = len(bids), len(asks)
    if nb == 0 or na == 0:
        return None
    b1, bq1 = bids.peekitem(-1)
    a1, aq1 = asks.peekitem(0)
    if a1 <= b1:
        return None
    mid = 0.5 * (a1 + b1)
    bk, ak = bids.keys(), asks.keys()
    bv, av = bids.values(), asks.values()
    b5 = sum(bv[nb - 5:]) if nb >= 5 else sum(bv)
    a5 = sum(av[:5])
    b20 = sum(bv[max(nb - 20, 0):])
    a20 = sum(av[:20])
    lo = bids.bisect_left(mid * (1 - 5e-4))
    hi = asks.bisect_right(mid * (1 + 5e-4))
    bb = sum(bv[lo:])
    ab = sum(av[:hi])
    micro = (b1 * aq1 + a1 * bq1) / (bq1 + aq1)
    return (mid, micro, (bq1 - aq1) / (bq1 + aq1), (b5 - a5) / (b5 + a5), (b20 - a20) / (b20 + a20),
            (bb - ab) / (bb + ab) if bb + ab > 0 else 0.0)


def binance_book_states(market, symbol, day):
    """(r, bids, asks) after each diff, from snapshot + diffs (the books are reused: copy what you keep)."""
    snaps = []
    for o in read_lines(binance_files(market, symbol, "snapshot", day)):
        bk = o["d"].get("book") or {}
        if "lastUpdateId" in bk:
            snaps.append((o["r"], bk))
    snaps.sort(key=lambda x: x[1]["lastUpdateId"])
    bids, asks = SortedDict(), SortedDict()
    synced, last_u, si, last_mid = False, None, 0, None
    for o in read_lines(binance_files(market, symbol, "depth", day)):
        d = o["d"]
        U, u = d["U"], d["u"]
        if synced:
            ok = (d.get("pu") == last_u) if market == "perp" else (U == last_u + 1)
            if not ok:
                synced = False
        if not synced:
            while si < len(snaps) and snaps[si][1]["lastUpdateId"] < U - 1:
                si += 1
            if si >= len(snaps):
                continue
            lid = snaps[si][1]["lastUpdateId"]
            if u < lid or (market == "spot" and U > lid + 1) or (market == "perp" and U > lid):
                continue
            bk = snaps[si][1]
            m = 0.5 * (float(bk["bids"][0][0]) + float(bk["asks"][0][0]))
            bids, asks = SortedDict(), SortedDict()
            _levels_into(bids, bk["bids"], m * (1 - BOOK_BAND), m * (1 + BOOK_BAND))
            _levels_into(asks, bk["asks"], m * (1 - BOOK_BAND), m * (1 + BOOK_BAND))
            synced = True
        last_u = u
        m = last_mid if last_mid is not None else 0.5 * (bids.peekitem(-1)[0] + asks.peekitem(0)[0])
        lo, hi = m * (1 - BOOK_BAND), m * (1 + BOOK_BAND)
        _levels_into(bids, d["b"], lo, hi)
        _levels_into(asks, d["a"], lo, hi)
        if bids and asks and asks.peekitem(0)[0] > bids.peekitem(-1)[0]:
            last_mid = 0.5 * (bids.peekitem(-1)[0] + asks.peekitem(0)[0])
            yield o["r"], bids, asks


def binance_book(market, symbol, day):
    """(r, mid, microprice, imb L1, imb top 5, imb top 20, imb within 5 bp) after each diff, from snapshot + diffs."""
    out = [(r,) + _features(bids, asks) for r, bids, asks in binance_book_states(market, symbol, day)]
    a = np.array(out)
    return a[np.argsort(a[:, 0], kind="stable")]


# ---- Coinbase (box recorder, from 2026-10-31) --------------------------------------------------------------------

def coinbase(coin, day):
    """{"cb_trade": (r, price), "cb_mid": (r, mid)} from the Exchange feed matches and ticker; {} when not recorded."""
    out = {}
    for kind, name in (("trade", "cb_trade"), ("ticker", "cb_mid")):
        files = sorted(glob.glob(str(COINBASE / str(day) / f"coinbase_{PRODUCT[coin]}_{kind}_*.jsonl.gz")))
        rows = []
        for o in read_lines(files):
            d = o["d"]
            try:
                if kind == "trade":
                    rows.append((o["r"], float(d["price"])))
                else:
                    rows.append((o["r"], 0.5 * (float(d["best_bid"]) + float(d["best_ask"]))))
            except (KeyError, TypeError, ValueError):
                continue
        if len(rows) > 1000:
            a = np.array(rows)
            a = a[np.argsort(a[:, 0], kind="stable")]
            out[name] = (a[:, 0], a[:, 1])
    return out


# ---- Chainlink ---------------------------------------------------------------------------------------------------

def chainlink(coin, day, source="pmdata"):
    """Per observation second: (second, price, receive µs); the strike map second -> TWAP60. The box-clock days
    (`source` recorder) use our RTDS log converted to the same schema (it arrives about 290 ms after PMData's)."""
    root = RECORDER_PM if source == "recorder" else PMDATA
    frames, tw = [], []
    for d in (day - timedelta(days=1), day, day + timedelta(days=1)):
        p = root / f"chainlink/spot/{PAIR[coin]}/{d}.parquet"
        if p.exists():
            frames.append(pq.read_table(p, columns=["observationsTimestamp", "receiveMicrosecondTimestamp", "price"]).to_pandas())
        p = root / f"chainlink/twap60/{PAIR[coin]}/{d}.parquet"
        if p.exists():
            tw.append(pq.read_table(p, columns=["observationsTimestamp", "price"]).to_pandas())
    sp = pd.concat(frames)
    sec = us(sp.observationsTimestamp) // 1_000_000
    px = sp.price.astype(float).values / 1e18
    rc = us(sp.receiveMicrosecondTimestamp)
    o = np.lexsort((rc, sec))
    sec, px, rc = sec[o], px[o], rc[o]
    first = np.r_[True, sec[1:] != sec[:-1]]
    sec, px, rc = sec[first], px[first], rc[first]
    twd = pd.concat(tw)
    strike = dict(zip(us(twd.observationsTimestamp) // 1_000_000, twd.price.astype(float).values / 1e18))
    return sec, px, rc, strike


# ---- grid --------------------------------------------------------------------------------------------------------

def at(series_t, values, t):
    """Value of the last row with time <= t (NaN before the first row)."""
    i = np.searchsorted(series_t, t, side="right") - 1
    v = values[np.clip(i, 0, None)]
    return np.where(i >= 0, v, np.nan)


def V_scalar(a, b):
    n = b - a + 1
    s1 = (a + b) * n / 2.0
    s2 = (b * (b + 1) * (2 * b + 1) - (a - 1) * a * (2 * a - 1)) / 6.0
    return s1 + (s2 - s1 - n * (a * a - a))


def build(coin: str, day: date, source: str, cross_btc=None):
    sec, cpx, crc, strike = chainlink(coin, day, source)
    base = int(sec[0])
    n_sec = int(sec[-1]) - base + 1
    grid_px = np.full(n_sec, np.nan)
    grid_px[sec - base] = cpx
    grid_px = pd.Series(grid_px).ffill().values         # missing seconds keep the last report (as the lab chain does)
    cs = np.r_[0.0, np.cumsum(grid_px)]
    d1 = np.r_[0.0, np.diff(grid_px)]
    cs2 = np.r_[0.0, np.cumsum(d1 * d1)]
    # receive order: the latest observation second received by each time
    ro = np.argsort(crc, kind="stable")
    rc_sorted = crc[ro]
    sec_by_recv = np.maximum.accumulate(sec[ro])

    sym = SYMBOL[coin]
    trades = {m: binance_trades(m, sym, day) for m in ("spot", "perp")}
    books = {m: binance_book(m, sym, day) for m in ("spot", "perp")}
    cb = coinbase(coin, day) if source == "recorder" else {}

    parts = []
    for S, book, outcome, flow in pm_markets(coin, day, source):
        if book is None or S not in strike:
            continue
        E = S + WINDOW_S
        t = (S + EDGE_S) * 1_000_000 + np.arange(0, (WINDOW_S - 2 * EDGE_S) * 10) * STEP_US
        bt = book[:, 0]
        bid, ask = at(bt, book[:, 1], t), at(bt, book[:, 2], t)
        row = {"S": np.full(len(t), S, np.int64), "t": t, "tau": (E * 1_000_000 - t) / 1e6,
               "bid": bid, "ask": ask, "mid": 0.5 * (bid + ask), "spread": ask - bid,
               "bq": at(bt, book[:, 3], t), "aq": at(bt, book[:, 4], t), "outcome": np.full(len(t), outcome)}
        row["pm_imb"] = (row["bq"] - row["aq"]) / (row["bq"] + row["aq"])
        for h in HORIZONS:
            th = t + int(h * 1e6)
            row[f"mid_{h}"] = 0.5 * (at(bt, book[:, 1], th) + at(bt, book[:, 2], th))
        if flow is not None:
            f_now = at(flow[:, 0], flow[:, 1], t)
            f_then = at(flow[:, 0], flow[:, 1], t - 5_000_000)
            row["pm_flow5"] = np.nan_to_num(f_now) - np.nan_to_num(f_then)
        else:
            row["pm_flow5"] = np.zeros(len(t))

        # Chainlink state at t: the latest observation second received
        j = np.searchsorted(rc_sorted, t, side="right") - 1
        u = np.where(j >= 0, sec_by_recv[np.clip(j, 0, None)], -1)
        u = np.minimum(u, E - 1)
        iu = (u - base).astype(np.int64)
        valid = (j >= 0) & (iu >= SIGMA_S)
        iu = np.clip(iu, SIGMA_S, n_sec - 1)
        cl = grid_px[iu]
        i_a = E - TWAP_N - base
        known = np.where(iu >= i_a, cs[iu + 1] - cs[i_a], 0.0)
        K = strike[S]
        need = TWAP_N * K - known
        lo = np.maximum(E - TWAP_N, u + 1)
        n_unk = np.maximum((E - 1) - lo + 1, 0).astype(float)
        sig = np.sqrt(np.maximum(cs2[iu + 1] - cs2[iu + 1 - SIGMA_S], 0.0) / SIGMA_S)
        sig = np.maximum(sig, 1e-6 * cl)
        Vv = V_scalar((lo - u).astype(float), ((E - 1) - u).astype(float))
        den = sig * np.sqrt(np.maximum(Vv, 1e-12))

        def fair(spot):
            z = (n_unk * spot - need) / den
            return np.where(n_unk > 0, ndtr(z), (-need >= 0).astype(float)) * 100.0

        row["fair_cl"] = fair(cl)
        z0 = (n_unk * cl - need) / den
        row["delta_bp"] = np.exp(-0.5 * z0 * z0) / math.sqrt(2 * math.pi) * n_unk * cl * 1e-4 / den * 100.0
        row["valid"] = valid & (n_unk > 0)
        then_t = (u * 1_000_000) - CHAINLINK_LAG_US

        sources = {
            "spot_trade": (trades["spot"][:, 0], trades["spot"][:, 1]),
            "perp_trade": (trades["perp"][:, 0], trades["perp"][:, 1]),
            "spot_mid": (books["spot"][:, 0], books["spot"][:, 1]),
            "perp_mid": (books["perp"][:, 0], books["perp"][:, 1]),
            "spot_micro": (books["spot"][:, 0], books["spot"][:, 2]),
            "perp_micro": (books["perp"][:, 0], books["perp"][:, 2]),
        }
        sources.update(cb)
        for name, (st, sv) in sources.items():
            lp = np.log(sv)
            now = at(st, lp, t)
            ref = at(st, lp, then_t)
            r = now - ref
            fr = fair(cl * np.exp(r))
            row[f"fair_{name}"] = fr
            for L in LOOKBACKS:
                back = at(st, lp, t - int(L * 1e6))
                row[f"mom_{name}_{L}"] = fr - fair(cl * np.exp(r - (now - back)))
        for m in ("spot", "perp"):
            bk = books[m]
            for k, col in (("imb1", 3), ("imb5", 4), ("imb20", 5), ("imb5bp", 6)):
                row[f"{m}_{k}"] = at(bk[:, 0], bk[:, col], t) * row["delta_bp"]
            tr = trades[m]
            for L in (1, 5):
                fl = at(tr[:, 0], tr[:, 2], t) - at(tr[:, 0], tr[:, 2], t - L * 1_000_000)
                row[f"{m}_flow{L}"] = fl / 1e6 * row["delta_bp"]     # million USD of net taker buys x delta
        if cross_btc is not None:
            ct, cv = cross_btc
            lp = np.log(cv)
            now = at(ct, lp, t)
            for L in LOOKBACKS:
                row[f"btc_mom_{L}"] = (now - at(ct, lp, t - int(L * 1e6))) * 1e4 * row["delta_bp"]
        parts.append(pd.DataFrame(row))
    df = pd.concat(parts, ignore_index=True)
    for c in df.columns:
        if df[c].dtype == np.float64 and c not in ("t",):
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
    day = date.fromisoformat(a.day)
    out = Path(a.out) / a.pm / a.coin / f"{a.day}.parquet"
    if out.exists() and not a.force:
        print("exists", out)
        return
    cross = None
    if a.coin != "btc":
        tr = binance_trades("spot", "BTCUSDT", day)
        cross = (tr[:, 0], tr[:, 1])
    df = build(a.coin, day, a.pm, cross)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".tmp")
    df.to_parquet(tmp, index=False)
    os.replace(tmp, out)
    print(a.coin, a.day, a.pm, len(df), "rows ->", out)


if __name__ == "__main__":
    sys.exit(main())
