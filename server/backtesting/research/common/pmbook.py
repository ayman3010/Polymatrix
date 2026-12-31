"""Touch of the Up/Down book at given times, from PMData-shaped l2 parquet (PMData or scripts/recorder_to_pmdata.py).

    from common import pmbook
    path = pmbook.find("btc-updown-5m-1794268800")          # PMData first, then the recorder copy; None if absent
    t = pmbook.Touch(path)
    t.at(ms, "U")   # (bid, ask, bid_size, ask_size) of the Up token at the last book event <= ms; None before the first
    t.at(ms, "D")   # the same for the Down token (Down ask = 1 - Up bid, Down ask size = Up bid size)
    t.mid(ms, tok)

The l2 file holds the Up book only. An empty side is NaN here (PMData writes bid 0 and ask 1 for an empty side).
Touch sizes: the last `book` snapshot or `price_change` of that price and side at or before ms, whichever is later.
"""
from __future__ import annotations

import os
from pathlib import Path

import numpy as np
import pyarrow.parquet as pq

SSD = Path(os.environ.get("SSD", "./data"))
ROOTS = [SSD / "sources/pmdata/polymarket/l2", SSD / "sources/polymarket-recorder/pmdata/polymarket/l2"]


def find(slug: str) -> Path | None:
    """The l2 file of a slug `<coin>-updown-<tf>-<start>`: the day folder is the UTC day of the start."""
    import datetime as dt
    coin, _, tf, start = slug.split("-")
    day = dt.datetime.fromtimestamp(int(start), dt.timezone.utc).date().isoformat()
    for root in ROOTS:
        p = root / coin / tf / day / f"{slug}.parquet"
        if p.exists():
            return p
    return None


_GAPS: dict = {}


def gaps(path: Path) -> list[tuple[float, float]]:
    """Recorder gaps (ms, ms) of the market in `path`, from its day manifest (PMData files have none)."""
    man = path.parent / "manifest.json"
    if man not in _GAPS:
        import json
        out = {}
        if man.exists():
            m = json.loads(man.read_text())
            for r in m.get("markets", []) or []:
                out[r.get("market")] = [(g["last_frame_us"] / 1000, g["first_frame_us"] / 1000)
                                        for g in r.get("gaps", []) or []]
        _GAPS[man] = out
    return _GAPS[man].get(path.stem, [])


def _round(x):
    return np.round(np.asarray(x, float), 4)


class Touch:
    def __init__(self, path: Path):
        cols = ["timestamp", "event_type", "ask_prices", "ask_sizes", "bid_prices", "bid_sizes", "pc_price",
                "pc_size", "pc_side", "best_bid", "best_ask"]
        df = pq.read_table(path, columns=cols).to_pandas()
        df = df[df.event_type.isin(["book", "price_change"])].reset_index(drop=True)
        df["ms"] = df["timestamp"].astype("int64") // 1000
        df = df.sort_values("ms", kind="stable").reset_index(drop=True)
        is_book = (df.event_type == "book").to_numpy()
        bb = df.best_bid.to_numpy(float).copy()
        ba = df.best_ask.to_numpy(float).copy()
        for i in np.flatnonzero(is_book):
            bp, ap = df.bid_prices.iat[i], df.ask_prices.iat[i]
            bb[i] = max(bp) if bp is not None and len(bp) else np.nan
            ba[i] = min(ap) if ap is not None and len(ap) else np.nan
        bb[bb <= 0] = np.nan
        ba[ba >= 1] = np.nan
        self.ms = df.ms.to_numpy()
        self.bb, self.ba = _round(bb), _round(ba)
        self.is_book = is_book
        self.book_idx = np.flatnonzero(is_book)
        self.books = {int(i): ({round(float(p), 4): float(s) for p, s in zip(df.bid_prices.iat[i], df.bid_sizes.iat[i])},
                               {round(float(p), 4): float(s) for p, s in zip(df.ask_prices.iat[i], df.ask_sizes.iat[i])})
                      for i in self.book_idx}
        pc = ~is_book
        self.pc_ms = self.ms
        self.pc_idx = np.flatnonzero(pc)
        self.pc_price = _round(df.pc_price.to_numpy(float))
        self.pc_size = df.pc_size.to_numpy(float)
        self.pc_buy = (df.pc_side == "BUY").to_numpy()

    def _size(self, i: int, price: float, buy: bool) -> float:
        """Size at `price` on the bid (buy) or ask side at row i."""
        k = np.searchsorted(self.book_idx, i, side="right") - 1
        b0 = int(self.book_idx[k]) if k >= 0 else -1
        lo = np.searchsorted(self.pc_idx, b0, side="right")
        hi = np.searchsorted(self.pc_idx, i, side="right")
        rows = self.pc_idx[lo:hi]
        hit = rows[(self.pc_price[rows] == price) & (self.pc_buy[rows] == buy)]
        if len(hit):
            return float(self.pc_size[hit[-1]])
        if b0 >= 0:
            bids, asks = self.books[b0]
            return float((bids if buy else asks).get(price, 0.0))
        return float("nan")

    def at(self, ms: float, tok: str):
        i = int(np.searchsorted(self.ms, ms, side="right")) - 1
        if i < 0:
            return None
        bb, ba = float(self.bb[i]), float(self.ba[i])
        bs = self._size(i, bb, True) if not np.isnan(bb) else 0.0
        as_ = self._size(i, ba, False) if not np.isnan(ba) else 0.0
        if tok == "U":
            return bb, ba, bs, as_
        return (round(1 - ba, 4) if not np.isnan(ba) else np.nan, round(1 - bb, 4) if not np.isnan(bb) else np.nan,
                as_, bs)

    def mid(self, ms: float, tok: str) -> float:
        st = self.at(ms, tok)
        if st is None:
            return float("nan")
        b, a = st[0], st[1]
        if np.isnan(b) or np.isnan(a):
            return float("nan")
        return (b + a) / 2
