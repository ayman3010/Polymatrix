"""Binance spot (or USD-M perp) trades from the raw recorder files, as the stale-ask bots receive them.

Raw files: `<root>/raw/<day>/spot_<SYMBOL>_trade_<YYYYMMDD>T<HH>_<session>.jsonl.gz`, one JSON line per trade
(`d.T` trade time in ms, `d.p` price). Files that were damaged on the drive are salvaged in place and listed in
`<root>/quarantine/SALVAGED.jsonl`; the part of the hour after their last record is lost.

The bots read Binance's aggTrade stream directly and forward a trade only when its price differs from the last
price forwarded (`crypto_price_stream_service._on_binance_trade`). aggTrade merges trades at one price, so the
price changes of the raw trade stream are the updates the bots see. Each update is received the measured feed age
after the trade (docs/live_trading.md section 6: direct websocket, p50 107 ms); its Event receipt time is that
receive time, and the engine delivers it to the strategy at that time with no further data delay.

With `market="perp"` the feed reads `perp_<SYMBOL>_trade_*` files and keeps only the order-book trades (`d.X` MARKET),
as the bots' perp stream does (`crypto_price_stream_service._normalize_perp_trade`). The recorder's receive lag of
the perp trades is the spot one (p50 105 ms on 2026-10-30), so the feed age is the same. No vision fallback.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from threading import Lock

from .data import close_duckdb, duckdb_connection, digest
from .input_cache import read_arrays, write_arrays
from .types import Event, SECOND

ROOT = Path(__file__).resolve().parents[3]
DEFAULT_BINANCE = ROOT / "server/backtesting/data/binance-recorder"
DRIVE_BINANCE = Path("./data/sources/binance-recorder")
# Binance public data (data.binance.vision), daily spot aggTrades zips for the days before the recorder ran:
# <VISION_ROOT>/<SYMBOL>/<SYMBOL>-aggTrades-<YYYY-MM-DD>.zip (the site's own path), one CSV (agg id, price, qty, first id, last id, time, ...).
VISION_ROOT = Path("./data/sources/binance-vision/spot/daily/aggTrades")
FEED_AGE_US = 107_000          # Binance trade to our receive, direct websocket p50
GAP_REPORT_US = 60 * SECOND    # a recorder outage; quiet spells of 5 s or more are normal (the bots then see no fair value)
SYMBOLS = {"btc": "BTCUSDT", "eth": "ETHUSDT", "sol": "SOLUSDT", "xrp": "XRPUSDT"}

_new, _set = object.__new__, object.__setattr__


def vision_file(symbol, hour):
    path = VISION_ROOT / symbol / f"{symbol}-aggTrades-{hour:%Y-%m-%d}.zip"
    return path if path.is_file() else None


def _vision_day(path):
    """(trade time us, price) of one daily aggTrades zip. The spot files give microseconds from 2025 on, and
    milliseconds before; aggTrade merges the trades of one taker order at one price, so its price changes are the
    raw stream's."""
    import zipfile
    import numpy as np
    import pandas as pd
    with zipfile.ZipFile(path) as archive:
        with archive.open(archive.namelist()[0]) as stream:
            data = pd.read_csv(stream, header=None, usecols=[1, 5], dtype=str).rename(columns={1: "p", 5: "t"})
    data = data[data["t"].str.isdigit()]            # a header line, in the files that have one
    times, prices = data["t"].astype(np.int64).to_numpy(), data["p"].astype(np.float64).to_numpy()
    if len(times) and times[0] < 10 ** 14:
        times = times * 1000
    return times, prices


def _relative(path, root):
    return f"vision/{path.name}" if path.suffix == ".zip" else str(path.relative_to(root))


def default_root() -> Path:
    return DEFAULT_BINANCE if DEFAULT_BINANCE.exists() else DRIVE_BINANCE


def _event(receipt, exchange, source, row, asset, price):
    """Event(..., "binance", ...) without the frozen-dataclass __init__ (hundreds of thousands per day).
    `price` is the float the bots use, not a Decimal."""
    event = _new(Event)
    _set(event, "__dict__", {"receipt_us": receipt, "exchange_us": exchange, "source": source, "row": row,
                             "kind": "binance", "market": "", "asset": asset, "bids": (), "asks": (),
                             "side": "", "price": price, "size": None, "best_bid": None,
                             "best_ask": None, "version": "", "expires_us": None, "valid_from_us": None,
                             "mode": "", "notice_us": None})
    return event


@dataclass
class BinanceFeed:
    """Price-change updates of one or more coins over [start_us, end_us) of receive time."""
    root: Path
    assets: tuple
    start_us: int
    end_us: int
    feed_age_us: int = FEED_AGE_US
    market: str = "spot"                              # "spot" or "perp" (Binance USD-M futures)
    sources: dict = field(default_factory=dict)       # relative raw path -> "bytes:<size>"
    missing: list = field(default_factory=list)       # hours with no raw file
    gaps: list = field(default_factory=list)          # {asset, from_us, to_us, seconds, cause}
    _arrays: dict = field(default_factory=dict)

    def hours(self):
        first = (self.start_us - self.feed_age_us) // (3600 * SECOND) * 3600
        last = (self.end_us - 1) // SECOND
        hour = datetime.fromtimestamp(first, timezone.utc)
        while hour.timestamp() <= last:
            yield hour
            hour += timedelta(hours=1)

    def files(self, asset):
        """(path, hour) per raw hour file of this coin, recording missing hours. An hour with no raw file reads
        the Binance public daily aggTrades file of that day (`vision_file`), when it is on the drive."""
        symbol = SYMBOLS[asset]
        for hour in self.hours():
            folder = self.root / "raw" / hour.strftime("%Y-%m-%d")
            found = (sorted(folder.glob(f"{self.market}_{symbol}_trade_{hour:%Y%m%dT%H}_*.jsonl.gz"))
                     if folder.is_dir() else [])
            if not found:
                vision = vision_file(symbol, hour) if self.market == "spot" else None
                if vision is not None:
                    self.sources[f"vision/{vision.name}"] = f"bytes:{vision.stat().st_size}"
                    yield vision, hour
                    continue
                self.missing.append(f"raw/{hour:%Y-%m-%d}/{self.market}_{symbol}_trade_{hour:%Y%m%dT%H}")
            for path in found:
                self.sources[str(path.relative_to(self.root))] = f"bytes:{path.stat().st_size}"
                yield path, hour

    def record_files(self):
        """Record the raw files (and missing hours) of every coin without reading them."""
        for asset in self.assets:
            for _ in self.files(asset):
                pass
        return self.sources

    def salvaged(self):
        path = self.root / "quarantine" / "SALVAGED.jsonl"
        if not path.is_file():
            return {}
        rows = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
        return {row["name"]: row for row in rows}

    def source_identity(self, asset, files=None):
        """Stable local file identity for all raw hours selected for this feed window."""
        files = list(self.files(asset)) if files is None else files
        salvage_file = self.root / "quarantine" / "SALVAGED.jsonl"
        sources = []
        for path, _ in files:
            stat = path.stat()
            sources.append([_relative(path, self.root), stat.st_size, stat.st_mtime_ns,
                            stat.st_ctime_ns, stat.st_ino])
        return {"root": str(self.root.resolve()), "asset": asset, "market": self.market,
                "start_us": self.start_us, "end_us": self.end_us,
                "feed_age_us": self.feed_age_us, "sources": sources,
                "salvage_sha256": digest(salvage_file) if salvage_file.is_file() else None}

    def load(self, asset):
        """(exchange_us, price) numpy arrays of the price changes, in trade order."""
        if asset in self._arrays:
            return self._arrays[asset]
        import numpy as np
        files = list(self.files(asset))
        identity = {"kind": "binance", "schema": 1, "code_sha256": digest(Path(__file__)), "asset": asset,
                    **self.source_identity(asset, files)}
        cached = read_arrays(identity, ("times", "prices", "gaps_json"))
        if cached is not None:
            self.gaps.extend(json.loads(cached["gaps_json"].item()))
            self._arrays[asset] = (cached["times"], cached["prices"])
            return self._arrays[asset]
        salvaged = self.salvaged()
        times, prices = [], []
        gap_start = len(self.gaps)
        con, spill = duckdb_connection(memory_limit="512MB", threads="2")
        days = {}
        try:
            for path, hour in files:
                if path.suffix == ".zip":
                    if path not in days:
                        days.clear()
                        days[path] = _vision_day(path)
                    t, p = days[path]
                    lo, hi = int(hour.timestamp()) * SECOND, int(hour.timestamp() + 3600) * SECOND
                    inside = (t >= lo) & (t < hi)
                    times.append(t[inside])
                    prices.append(p[inside])
                    continue
                try:
                    if self.market == "perp":
                        data = con.execute(
                            "SELECT d.T AS t, CAST(d.p AS DOUBLE) AS p FROM read_json(?, format='newline_delimited', "
                            "columns={'r': 'BIGINT', 'd': 'STRUCT(T BIGINT, p VARCHAR, X VARCHAR)'}) "
                            "WHERE d.T IS NOT NULL AND d.X = 'MARKET'", [str(path)]).fetchnumpy()
                    else:
                        data = con.execute(
                            "SELECT d.T AS t, CAST(d.p AS DOUBLE) AS p FROM read_json(?, format='newline_delimited', "
                            "columns={'r': 'BIGINT', 'd': 'STRUCT(T BIGINT, p VARCHAR)'}) WHERE d.T IS NOT NULL",
                            [str(path)]).fetchnumpy()
                except Exception as error:      # a damaged file: report the hour as lost and go on
                    self.gaps.append({"asset": asset, "from_us": int(hour.timestamp()) * SECOND,
                                      "to_us": int(hour.timestamp() + 3600) * SECOND, "seconds": 3600,
                                      "cause": f"unreadable {path.name}: {str(error)[:120]}"})
                    continue
                times.append(np.asarray(data["t"], dtype=np.int64) * 1000)
                prices.append(np.asarray(data["p"], dtype=np.float64))
                lost = salvaged.get(path.name)
                if lost is not None:
                    last = datetime.fromisoformat(lost["last_record_time"].replace("Z", "+00:00"))
                    end = hour + timedelta(hours=1)
                    self.gaps.append({"asset": asset, "from_us": int(last.timestamp() * SECOND),
                                      "to_us": int(end.timestamp()) * SECOND,
                                      "seconds": round((end - last).total_seconds(), 1),
                                      "cause": f"salvaged file {path.name}"})
        finally:
            close_duckdb(con, spill)
        if times:
            t, p = np.concatenate(times), np.concatenate(prices)
            order = np.argsort(t, kind="stable")    # files of one hour from two sessions can overlap
            t, p = t[order], p[order]
        else:
            t, p = np.zeros(0, np.int64), np.zeros(0, np.float64)
        keep = np.ones(len(p), bool)
        keep[1:] = p[1:] != p[:-1]                   # the bots forward price changes only
        t, p = t[keep], p[keep]
        receipt = t + self.feed_age_us
        inside = (receipt >= self.start_us - 60 * SECOND) & (receipt < self.end_us)
        t, p = t[inside], p[inside]
        self._gap_report(asset, t)
        try:
            write_arrays(identity, {"times": t, "prices": p,
                                    "gaps_json": np.asarray(json.dumps(self.gaps[gap_start:], sort_keys=True))})
        except OSError:
            pass  # Raw feed remains usable if the derived cache cannot be written.
        self._arrays[asset] = (t, p)
        return t, p

    def _gap_report(self, asset, t):
        import numpy as np
        if not len(t):
            self.gaps.append({"asset": asset, "from_us": self.start_us, "to_us": self.end_us,
                              "seconds": (self.end_us - self.start_us) / SECOND, "cause": "no trades"})
            return
        edges = np.concatenate(([self.start_us - self.feed_age_us], t, [self.end_us - self.feed_age_us]))
        for i in np.flatnonzero(np.diff(edges) >= GAP_REPORT_US):
            a, b = int(edges[i]), int(edges[i + 1])
            if any(g["asset"] == asset and g["from_us"] <= a + SECOND and b <= g["to_us"] + SECOND
                   for g in self.gaps if g["cause"] != "no update for 60 s or more"):
                continue
            self.gaps.append({"asset": asset, "from_us": a, "to_us": b, "seconds": round((b - a) / SECOND, 1),
                              "cause": "no update for 60 s or more"})

    def events(self):
        """Receipt-ordered binance Events of every coin (one stream per coin, merged by the caller)."""
        import heapq
        def stream(asset):
            t, p = self.load(asset)
            source = f"binance:{SYMBOLS[asset]}"
            return (_event(int(x) + self.feed_age_us, int(x), source, i, asset, float(y))
                    for i, (x, y) in enumerate(zip(t.tolist(), p.tolist())))
        # Each generator binds its own coin and source. A generator in the loop body read the loop's
        # last coin, so a multi-coin run gave every update the last coin's name.
        return heapq.merge(*(stream(asset) for asset in self.assets), key=lambda event: event.key)

    def report(self):
        name = "Binance USD-M perp trades (MARKET only)" if self.market == "perp" else "Binance spot trades"
        return {"feed": f"{name}, price changes only (raw recorder files)",
                "feed_age_ms": self.feed_age_us / 1000, "missing_hours": sorted(set(self.missing)),
                "gaps": sorted(self.gaps, key=lambda g: (g["asset"], g["from_us"]))}


_FILE_CACHE = {}
_FILE_ORDER = []
_FILE_LOCK = Lock()
_VISION_CACHE = None


def _remember_file(key, times, prices):
    with _FILE_LOCK:
        if key not in _FILE_CACHE:
            _FILE_ORDER.append(key)
        _FILE_CACHE[key] = (times, prices)
        while len(_FILE_ORDER) > 16:
            _FILE_CACHE.pop(_FILE_ORDER.pop(0), None)


def _vision_cached(path):
    """One daily aggTrades zip at a time. A chart window is one or two hours of that day."""
    global _VISION_CACHE
    stat = path.stat()
    key = (str(path), stat.st_mtime_ns, stat.st_size)
    cached = _VISION_CACHE
    if cached is not None and cached[0] == key:
        return cached[1]
    data = _vision_day(path)
    _VISION_CACHE = (key, data)
    return data


def _file_changes(path, hour):
    """(trade time us, price) of the price changes in one raw hour file, or one hour of a vision day."""
    import numpy as np
    stat = path.stat()
    key = (str(path), hour.strftime("%Y%m%dT%H"), stat.st_mtime_ns, stat.st_size)
    with _FILE_LOCK:
        cached = _FILE_CACHE.get(key)
    if cached is not None:
        return cached
    if path.suffix == ".zip":
        times, prices = _vision_cached(path)
        lo = int(hour.timestamp()) * SECOND
        hi = lo + 3600 * SECOND
        inside = (times >= lo) & (times < hi)
        times, prices = times[inside], prices[inside]
    else:
        con, spill = duckdb_connection(memory_limit="512MB", threads="2")
        try:
            data = con.execute(
                "SELECT d.T AS t, CAST(d.p AS DOUBLE) AS p FROM read_json(?, format='newline_delimited', "
                "columns={'r': 'BIGINT', 'd': 'STRUCT(T BIGINT, p VARCHAR)'}) "
                "WHERE d.T IS NOT NULL AND d.T >= ? AND d.T < ?",
                [str(path), int(hour.timestamp() * 1000), int(hour.timestamp() * 1000) + 3_600_000]).fetchnumpy()
        finally:
            close_duckdb(con, spill)
        times = np.asarray(data["t"], dtype=np.int64) * 1000
        prices = np.asarray(data["p"], dtype=np.float64)
    if len(prices):
        order = np.argsort(times, kind="stable")
        times, prices = times[order], prices[order]
        keep = np.ones(len(prices), dtype=bool)
        keep[1:] = prices[1:] != prices[:-1]
        times, prices = times[keep], prices[keep]
    else:
        times, prices = np.zeros(0, np.int64), np.zeros(0, np.float64)
    _remember_file(key, times, prices)
    return times, prices


def chart_spot(asset, start_ms, end_ms):
    """Binance spot price changes in ``[start_ms, end_ms]`` of trade time.

    Empty when this coin has no recorder file and no vision day for the window. The chart uses trade time,
    the same clock as the Chainlink observation time on the axis.
    """
    import numpy as np
    if asset not in SYMBOLS or end_ms < start_ms:
        return []
    root = default_root()
    feed = BinanceFeed(root, (asset,), int(start_ms) * 1000, int(end_ms) * 1000 + 1000)
    times, prices = [], []
    for path, hour in feed.files(asset):
        try:
            t, p = _file_changes(path, hour)
        except Exception:
            continue
        if len(t):
            times.append(t)
            prices.append(p)
    if not times:
        return []
    t, p = np.concatenate(times), np.concatenate(prices)
    order = np.argsort(t, kind="stable")
    t, p = t[order], p[order]
    inside = (t >= int(start_ms) * 1000) & (t <= int(end_ms) * 1000)
    t, p = t[inside], p[inside]
    if not len(p):
        return []
    keep = np.ones(len(p), dtype=bool)
    keep[1:] = p[1:] != p[:-1]
    t, p = t[keep], p[keep]
    return [{"t": int(x // 1000), "price": float(y)} for x, y in zip(t.tolist(), p.tolist())]
