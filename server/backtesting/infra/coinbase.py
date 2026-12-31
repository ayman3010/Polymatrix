"""Coinbase spot trades from the raw recorder files, for the chart overlay.

Raw files (server/backtesting/research/coinbase-recorder/coinbase_recorder.py, recorded since 2026-10-31 16:31 UTC):
`<root>/raw/<day>/coinbase_<PRODUCT>_trade_<YYYYMMDD>T<HH>_<run>.jsonl.gz`, one JSON line per message
`{"r": receive time us, "d": Coinbase message}`. Trades have `d.type == "match"` (`last_match` at connect is skipped),
`d.price` and `d.time` (ISO, us, 'Z'). A `.jsonl.gz.part` file is the hour being written: it is read up to its last
flush.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import gzip
import json
from pathlib import Path
from threading import Lock
import zlib

DRIVE_COINBASE = Path("./data/sources/coinbase-recorder")
PRODUCTS = {"btc": "BTC-USD", "eth": "ETH-USD", "sol": "SOL-USD"}

_FILE_CACHE: dict = {}
_FILE_ORDER: list = []
_FILE_LOCK = Lock()


def _iso_ms(text):
    return int(datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp() * 1000)


def _read_file(path):
    """(trade time ms, price) of the matches in one raw file, in file order. Stops at a damaged or unflushed tail."""
    rows = []
    try:
        with gzip.open(path, "rt") as stream:
            for line in stream:
                try:
                    d = json.loads(line)["d"]
                except (ValueError, KeyError, TypeError):
                    break
                if d.get("type") != "match":
                    continue
                try:
                    rows.append((_iso_ms(d["time"]), float(d["price"])))
                except (KeyError, TypeError, ValueError):
                    continue
    except (EOFError, OSError, zlib.error):
        pass
    return rows


def _file_rows(path):
    stat = path.stat()
    key = (str(path), stat.st_mtime_ns, stat.st_size)
    with _FILE_LOCK:
        cached = _FILE_CACHE.get(key)
    if cached is not None:
        return cached
    rows = _read_file(path)
    with _FILE_LOCK:
        if key not in _FILE_CACHE:
            _FILE_ORDER.append(key)
        _FILE_CACHE[key] = rows
        while len(_FILE_ORDER) > 16:
            _FILE_CACHE.pop(_FILE_ORDER.pop(0), None)
    return rows


def _files(product, start_ms, end_ms, root):
    hour = datetime.fromtimestamp(start_ms // 3_600_000 * 3600, timezone.utc)
    while hour.timestamp() * 1000 <= end_ms:
        folder = root / "raw" / hour.strftime("%Y-%m-%d")
        if folder.is_dir():
            stem = f"coinbase_{product}_trade_{hour:%Y%m%dT%H}_"
            for path in sorted(folder.glob(f"{stem}*.jsonl.gz*")):
                if path.name.startswith(stem) and path.name.endswith((".jsonl.gz", ".jsonl.gz.part")):
                    yield path
        hour += timedelta(hours=1)


def chart_spot(asset, start_ms, end_ms, root=DRIVE_COINBASE):
    """Coinbase price changes in ``[start_ms, end_ms]`` of trade time (the Binance overlay's clock).

    Empty when the recorder has no file for this coin and window.
    """
    product = PRODUCTS.get(asset)
    if product is None or end_ms < start_ms:
        return []
    rows = []
    for path in _files(product, int(start_ms), int(end_ms), Path(root)):
        try:
            rows.extend(row for row in _file_rows(path) if start_ms <= row[0] <= end_ms)
        except OSError:
            continue
    rows.sort(key=lambda row: row[0])     # files of one hour from two runs can overlap
    points, last = [], None
    for stamp, price in rows:
        if price != last:
            points.append({"t": stamp, "price": price})
            last = price
    return points
