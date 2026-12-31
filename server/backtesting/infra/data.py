"""Bounded PMData reader and checksummed, label-separated normalized bundles."""
from __future__ import annotations

from dataclasses import asdict
from contextlib import contextmanager
from datetime import date, datetime, timezone, timedelta
from functools import lru_cache
import gzip
import hashlib
import heapq
import json
import os
import io
from pathlib import Path
import re
import shutil

from .config import PRICE_HISTORY_US
from .policy import DEVELOPMENT_START, DEVELOPMENT_END, DevelopmentPolicy, LocalDataPolicy
from .types import ONE, Event, Label, Market, SECOND, dec, json_value
from .venues import incident_events

DEFAULT_PMDATA = Path(__file__).resolve().parents[1] / "data" / "pmdata"
# Our box recorder converted to the PMData layout (scripts/recorder_to_pmdata.py). It fills only the markets that
# PMData does not have; its source keys carry this folder name, so a run's data identity shows the source.
RECORDER_DIR = "recorder_pmdata"


def recorder_root(root: Path) -> Path:
    """The recorder fallback root next to a PMData root."""
    return Path(root).parent / RECORDER_DIR
L2_SERIES = (("btc", "5m"), ("eth", "5m"), ("sol", "5m"), ("btc", "15m"))


_new, _set = object.__new__, object.__setattr__


def _delta_event(receipt, exchange, source, row, market, asset, side, price, size, best_bid, best_ask):
    """Event(..., "delta", ...) without the frozen-dataclass __init__, which costs more than the rest of
    a row; the fields and their defaults are those of types.Event."""
    event = _new(Event)
    _set(event, "__dict__", {"receipt_us": receipt, "exchange_us": exchange, "source": source, "row": row,
                             "kind": "delta", "market": market, "asset": asset, "bids": (), "asks": (),
                             "side": side, "price": price, "size": size, "best_bid": best_bid,
                             "best_ask": best_ask, "version": "", "expires_us": None, "valid_from_us": None,
                             "mode": "", "notice_us": None})
    return event


class _DecimalCache(dict):
    """value -> dec(value), computed once per distinct value."""

    def __missing__(self, value):
        found = self[value] = dec(value)
        return found


def duckdb_connection(**settings):
    """A DuckDB connection with its own spill folder: parallel processes must not share temp files."""
    import duckdb
    import tempfile
    folder = tempfile.mkdtemp(prefix="pmdata-duckdb-")
    connection = duckdb.connect(config={**settings, "temp_directory": folder})
    return connection, folder


def close_duckdb(connection, folder):
    connection.close()
    shutil.rmtree(folder, ignore_errors=True)


@contextmanager
def deferred_duckdb_connection(**settings):
    """Share one connection when needed; cached replays never open the database."""
    connection = folder = None

    def get_connection():
        nonlocal connection, folder
        if connection is None:
            connection, folder = duckdb_connection(**settings)
        return connection

    try:
        yield get_connection
    finally:
        if connection is not None:
            close_duckdb(connection, folder)


def snapshot_levels(prices, sizes, price_converter=dec, size_converter=dec):
    """Decode one side of a full snapshot without conflating null with empty."""
    if prices is None or sizes is None:
        raise ValueError("Missing snapshot arrays")
    if len(prices) != len(sizes) or len(set(prices)) != len(prices):
        raise ValueError("Invalid snapshot arrays")
    return tuple(zip(map(price_converter, prices), map(size_converter, sizes)))


def local_l2_days(root: Path = DEFAULT_PMDATA, *, fallback=True) -> set[str]:
    """UTC day folders that contain at least one L2 parquet file, in PMData or in the recorder fallback."""
    days = set()
    root = Path(root)
    roots = (root, recorder_root(root)) if fallback else (root,)
    for asset, frame in L2_SERIES:
        for base in roots:
            directory = base / "polymarket" / "l2" / asset / frame
            if not directory.is_dir():
                continue
            for day in directory.iterdir():
                if not day.is_dir():
                    continue
                try:
                    date.fromisoformat(day.name)
                except ValueError:
                    continue
                if next(day.glob("*.parquet"), None) is None:
                    continue
                days.add(day.name)
    return days


def local_l2_window(root: Path = DEFAULT_PMDATA, *, earliest: str = "2026-08-14"):
    """Inclusive first day and exclusive end date from downloaded L2 files."""
    days = [day for day in local_l2_days(root) if day >= earliest]
    if not days:
        return None
    last = max(days)
    return min(days), (date.fromisoformat(last) + timedelta(days=1)).isoformat()


def digest(path):
    hasher = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def validated_official_winner_up(row, *, expected_slug=None, strict=False):
    """Validate one terminal official-cache row without inferring its winner."""
    if not isinstance(row, dict):
        raise ValueError("Unverified official resolution")
    slug = row.get("slug")
    prices = row.get("prices", [])
    if not (
        isinstance(slug, str)
        and bool(slug)
        and (expected_slug is None or slug == expected_slug)
        and row.get("closed") is True
        and row.get("resolution_status") == "resolved"
        and sorted(prices) == ["0", "1"]
        and row.get("winner") in {"Up", "Down"}
    ):
        raise ValueError("Unverified official resolution")
    if strict:
        retrieved_at = row.get("retrieved_at")
        try:
            retrieved = (
                datetime.fromisoformat(retrieved_at)
                if isinstance(retrieved_at, str)
                else None
            )
        except ValueError:
            retrieved = None
        if not (
            isinstance(prices, list)
            and row.get("source")
            == f"https://gamma-api.polymarket.com/markets/slug/{slug}"
            and retrieved is not None
            and retrieved.tzinfo is not None
            and row.get("published_us") is None
        ):
            raise ValueError("Unverified official resolution")
    return row["winner"] == "Up"


def write_json(path, value):
    Path(path).write_text(json.dumps(value, default=json_value, indent=2, sort_keys=True, allow_nan=False) + "\n")


@contextmanager
def deterministic_gzip(path):
    with Path(path).open("wb") as raw:
        with gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as compressed:
            with io.TextIOWrapper(compressed, encoding="utf-8", newline="\n") as text:
                yield text


def market_from_slug(slug, *, tick="0.01", min_size="5"):
    match = re.fullmatch(r"(btc|eth|sol|xrp)-updown-(5|15)m-(\d+)", slug)
    if not match:
        raise ValueError("Universe: BTC/ETH/SOL/XRP 5m and 15m")
    start = int(match[3]) * SECOND
    return Market(slug, match[1], start, start + int(match[2]) * 60 * SECOND, dec(tick), dec(min_size))


def scheduled_markets(policy, series, **settings):
    result = []
    for item in series:
        asset, frame = item.split(":")
        if frame not in {"5m", "15m"}:
            raise ValueError("Series must use 5m or 15m")
        step = int(frame[:-1]) * 60 * SECOND
        if policy.start_us % step or policy.end_us % step:
            raise ValueError("A scheduled universe requires boundaries aligned to its market duration")
        for start in range(policy.start_us, policy.end_us, step):
            result.append(market_from_slug(f"{asset}-updown-{frame}-{start // SECOND}", **settings))
    return result


class PMDataReader:
    def __init__(self, root: Path, markets: list[Market], policy: DevelopmentPolicy, *, venue_policy="halt_envelopes",
                 include_trades=True, include_prices=True, include_resolutions=True, fallback_root=None):
        if len({m.slug for m in markets}) != len(markets) or not markets:
            raise ValueError("Supply distinct explicit markets")
        for market in markets:
            policy.market(market)
            expected = market_from_slug(market.slug)
            if (market.asset, market.start_us, market.end_us) != (expected.asset, expected.start_us, expected.end_us):
                raise ValueError("Market metadata disagrees with slug lifecycle")
        self.root, self.markets, self.policy = Path(root), markets, policy
        # PMData wins when its file exists; the recorder root fills only the markets PMData lacks (book and trades
        # of one market always come from one source).
        self.fallback_root = Path(fallback_root) if fallback_root is not None else recorder_root(self.root)
        self.market_sources = {}
        self.sources, self.missing = {}, []
        self._manifests = {}
        self._checked_paths = {}
        if venue_policy not in {"halt_envelopes", "book_only"}:
            raise ValueError("Unknown venue policy")
        self.venue_policy = venue_policy
        self.include_trades, self.include_prices = include_trades, include_prices
        self._resolution_paths = set()
        if include_resolutions:
            for market in markets:
                day = datetime.fromtimestamp(market.start_us / SECOND, timezone.utc).strftime('%Y-%m-%d')
                frame = f'{(market.end_us-market.start_us)//(60*SECOND)}m'
                path = self.policy.path(self.root, self.root/'polymarket/resolutions'/market.asset/frame/(day+'.json'))
                if path.is_file():
                    self._resolution_paths.add(path)
                    self.sources[str(path.relative_to(self.root.resolve()))] = digest(path)

    def source_key(self, path: Path) -> str:
        """Source name of a checked file: relative to the PMData root, or 'recorder_pmdata/...' for a fallback."""
        path = Path(path)
        root = self.root.resolve()
        if path.is_relative_to(root):
            return str(path.relative_to(root))
        return f"{RECORDER_DIR}/{path.relative_to(self.fallback_root.resolve())}"

    def _checked(self, path: Path, *, price=False, root=None, record_missing=True):
        path = self.policy.path(root or self.root, path)
        if path in self._checked_paths:
            return self._checked_paths[path]
        if not path.exists():
            if record_missing:
                self.missing.append(self.source_key(path))
            self._checked_paths[path] = None
            return None
        manifest = path.with_suffix(".manifest.json") if price else path.parent / "manifest.json"
        if manifest not in self._manifests:
            self._manifests[manifest] = json.loads(manifest.read_text())
        raw = self._manifests[manifest]
        expected = raw if price else next((r for r in raw["files"] if Path(r["name"]).name == path.name), None)
        actual = digest(path)
        if expected is None or expected["sha256"] != actual or expected["bytes"] != path.stat().st_size:
            raise ValueError(f"Raw checksum/manifest mismatch: {path}")
        self.sources[self.source_key(path)] = actual
        self._checked_paths[path] = path
        return path

    def _price_file(self, asset, feed, day):
        """Checksum one Chainlink day file: PMData when present, else the box RTDS log converted by
        scripts/rtds_to_pmdata_chainlink.py (price only, no bid or ask)."""
        relative = Path("chainlink") / feed / f"{asset.upper()}USD" / f"{day}.parquet"
        prefer = os.environ.get("PMDATA_PREFER", "pmdata") == "recorder"
        if (prefer or not (self.root / relative).exists()) and (self.fallback_root / relative).exists():
            return self._checked(self.fallback_root / relative, price=True, root=self.fallback_root)
        return self._checked(self.root / relative, price=True)

    def market_file(self, market, kind):
        """Checksum and return one local book or trade file, or None when it is absent."""
        day = datetime.fromtimestamp(market.start_us / SECOND, timezone.utc).strftime("%Y-%m-%d")
        frame = f"{(market.end_us - market.start_us) // (60 * SECOND)}m"
        relative = Path("polymarket") / kind / market.asset / frame / day / f"{market.slug}.parquet"
        source = self.market_sources.get(market.slug)
        if source is None:
            book = Path("polymarket") / "l2" / market.asset / frame / day / f"{market.slug}.parquet"
            # PMDATA_PREFER=recorder (validation runs only) takes the recorder file even when PMData has one.
            prefer = os.environ.get("PMDATA_PREFER", "pmdata") == "recorder"
            recorded = (prefer or not (self.root / book).exists()) and (self.fallback_root / book).exists()
            source = self.market_sources[market.slug] = "recorder" if recorded else "pmdata"
        if source == "recorder":
            return self._checked(self.fallback_root / relative, root=self.fallback_root)
        return self._checked(self.root / relative)

    def record_market_files(self):
        """Checksum local book and trade files without loading their events."""
        books = 0
        for market in self.markets:
            books += self.market_file(market, "l2") is not None
            self.market_file(market, "trades")
        return books

    def record_reference_prices(self):
        """Checksum Chainlink spot and TWAP files that cover the policy window."""
        first_us = (self.policy.start_us - PRICE_HISTORY_US if isinstance(self.policy, LocalDataPolicy)
                    else max(DEVELOPMENT_START, self.policy.start_us - PRICE_HISTORY_US))
        first = datetime.fromtimestamp(first_us / SECOND, timezone.utc).date()
        last = datetime.fromtimestamp((self.policy.end_us - 1) / SECOND, timezone.utc).date()
        while first <= last:
            for asset in {market.asset for market in self.markets}:
                for feed in ("spot", "twap60"):
                    self._price_file(asset, feed, first)
            first += timedelta(days=1)

    def verify_sources(self):
        """Recheck every opened source before committing simulation outputs."""
        root = self.root.resolve()
        for path in self._checked_paths.values():
            if path is None:
                continue
            key = self.source_key(path)
            if self.sources.get(key) != digest(path):
                raise ValueError(f"Source changed during simulation: {path}")

    def iter_rows(self, path, *, price=False, labels_only=False):
        """Receipt-sorted rows. Subclasses filter books by overriding ``_rows``."""
        yield from self._rows(path, price=price, labels_only=labels_only)

    def _rows(self, path, price=False, labels_only=False, *, columns=None):
        # Per-file receipt sort handles audited physical regressions; physical row
        # number breaks ties. DuckDB can spill the sort; rows are fetched in chunks.
        con, spill = duckdb_connection(memory_limit="256MB", threads="1", preserve_insertion_order="false")
        try:
            clock = "receiveMicrosecondTimestamp" if price else "local_timestamp"
            timestamp = "observationsTimestamp" if price else "timestamp"
            paths = [str(p) for p in path] if isinstance(path, list) else str(path)
            fields = "event_type, winning_outcome, file_row_number, filename" if labels_only else "*"
            if columns is not None and not labels_only:
                fields = ", ".join('"' + name.replace('"', '""') + '"' for name in columns)
            extra = ', epoch_us("expiresAt") AS expires_us, epoch_us("validFromTimestamp") AS valid_from_us' if price else ""
            where = "WHERE event_type='market_resolved'" if labels_only else ""
            if price:
                # Filter before sorting/materializing daily reference files in Python.
                where = f'WHERE epoch_us("{clock}") >= {self.policy.start_us - PRICE_HISTORY_US} AND epoch_us("{clock}") < {self.policy.end_us}'
            scans = [(paths, where, [])]
            if isinstance(paths, list) and len(paths) > 12 and not price and not labels_only:
                # Restrict each sort to one receipt-hour and overlapping files.
                # File ranges are only a read plan; events retain their original
                # receipt timestamps and physical-row tie breaking.
                ranges = con.execute(f'SELECT filename, epoch_us(min("{clock}")), epoch_us(max("{clock}")) '
                                     'FROM read_parquet(?, filename=true) GROUP BY filename', [paths]).fetchall()
                ranges = [(name, lo, hi) for name, lo, hi in ranges if lo is not None]
                hour = 3600 * SECOND
                scans = []
                if ranges:
                    first = min(lo for _, lo, _ in ranges) // hour * hour
                    last = max(hi for _, _, hi in ranges)
                    for lower in range(first, last + 1, hour):
                        selected = [name for name, lo, hi in ranges if lo < lower+hour and hi >= lower]
                        if selected:
                            scans.append((selected, f'WHERE "{clock}" >= make_timestamp(?) AND "{clock}" < make_timestamp(?)', [lower, lower+hour]))
            for selected, predicate, bounds in scans:
                cursor = con.execute(f'SELECT {fields}, epoch_us("{clock}") AS r, epoch_us("{timestamp}") AS x {extra} '
                                     f'FROM read_parquet(?, file_row_number=true, filename=true) {predicate} '
                                     'ORDER BY r, filename, file_row_number', [selected, *bounds])
                names = [c[0] for c in cursor.description]
                while batch := cursor.fetchmany(4096):
                    for row in batch:
                        yield dict(zip(names, row))
        finally:
            close_duckdb(con, spill)

    def _market_events(self, kind):
        paths = [p for market in self.markets if (p := self.market_file(market, kind)) is not None]
        if not paths:
            return
        mapping = {m.slug: m for m in self.markets}
        root = self.root.resolve()
        # Resolve paths once per file, not once per event (millions of filesystem
        # path resolutions otherwise dominate a day-scale run).
        file_meta = {str(p): (p.stem, self.source_key(p)) for p in paths}
        # Decode only fields consumed below; timestamps are projected separately
        # as integer microseconds by _rows.
        columns = ["market_slug", "file_row_number", "filename"]
        columns += (["outcome", "side", "price", "size"] if kind == "trades" else
                    ["event_type", "bid_prices", "bid_sizes", "ask_prices", "ask_sizes",
                     "pc_side", "pc_price", "pc_size", "best_bid", "best_ask", "new_tick_size"])

        # Prices repeat heavily within a market. Cache their validated decimal
        # representation by text so values such as -0.0 retain their exact form.
        @lru_cache(maxsize=4096)
        def cached_price(text):
            return dec(text)

        def price_decimal(value):
            try:
                return cached_price(str(value))
            except ValueError:
                # Preserve dec's original error detail for malformed inputs.
                return dec(value)

        for row in self._rows(paths, columns=columns):
            file_slug, source = file_meta[row["filename"]]
            market = mapping.get(row.get("market_slug"))
            if market is None or file_slug != market.slug:
                raise ValueError("File/row market mismatch")
            common = (row["r"], row["x"], source, row["file_row_number"])
            if kind == "trades":
                side, price = str(row["side"]).upper(), price_decimal(row["price"])
                if str(row.get("outcome")).lower() not in {"up", "yes"}:
                    # Paper-trading rule: a Down print at q trades against Up quotes at 1 - q, so it
                    # counts as the opposite Up print for resting-order fills ("pair" marks it).
                    yield Event(*common, kind="trade", market=market.slug, asset=market.asset,
                                side="SELL" if side == "BUY" else "BUY", price=ONE - price,
                                size=dec(row["size"]), version="pair")
                    continue
                yield Event(*common, kind="trade", market=market.slug, asset=market.asset,
                            side=side, price=price, size=dec(row["size"]))
                continue
            event_type = row["event_type"]
            if event_type == "book":
                def levels(side):
                    return snapshot_levels(
                        row[f"{side}_prices"], row[f"{side}_sizes"], price_decimal, dec)
                yield Event(*common, kind="book", market=market.slug, asset=market.asset,
                            bids=levels("bid"), asks=levels("ask"))
            elif event_type == "price_change":
                yield Event(*common, kind="delta", market=market.slug, asset=market.asset,
                            side=str(row["pc_side"]).upper(), price=price_decimal(row["pc_price"]),
                            size=dec(row["pc_size"]),
                            best_bid=price_decimal(row["best_bid"]) if row["best_bid"] is not None else None,
                            best_ask=price_decimal(row["best_ask"]) if row["best_ask"] is not None else None)
            elif event_type == "tick_size_change":
                yield Event(*common, kind="tick", market=market.slug, asset=market.asset,
                            price=price_decimal(row["new_tick_size"]))
            elif event_type != "market_resolved":
                raise ValueError(f"Unknown L2 event {event_type}")

    @contextmanager
    def _quote_cursor(self, group, connection=None):
        """Shared causal L2 selection for event and columnar replay."""
        con, spill = (connection, None) if connection is not None else duckdb_connection(
            memory_limit="256MB", threads="1", preserve_insertion_order="false")
        try:
            if len(group) == 1:
                market, path, lower, upper = group[0]
                anchor, tick = con.execute("""
                    SELECT max(struct_pack(r := epoch_us(local_timestamp), n := file_row_number))
                               FILTER (WHERE event_type='book'),
                           max(struct_pack(r := epoch_us(local_timestamp), n := file_row_number))
                               FILTER (WHERE event_type='tick_size_change')
                    FROM read_parquet(?, file_row_number=true)
                    WHERE epoch_us(local_timestamp)<=?""", [str(path), lower]).fetchone()
                cursor = con.execute("""
                    SELECT market_slug IS NOT DISTINCT FROM ? AS same_market, event_type,
                           bid_prices, bid_sizes, ask_prices, ask_sizes,
                           pc_side, pc_price, pc_size, best_bid, best_ask, new_tick_size,
                           0 AS fid, file_row_number, epoch_us(local_timestamp) r, epoch_us(timestamp) x
                    FROM read_parquet(?, file_row_number=true)
                    WHERE event_type IN ('book','price_change','tick_size_change')
                      AND ((local_timestamp > make_timestamp(?)
                            OR (local_timestamp = make_timestamp(?) AND file_row_number >= ?))
                           OR (event_type='tick_size_change'
                               AND local_timestamp=make_timestamp(?) AND file_row_number=?))
                      AND local_timestamp<make_timestamp(?)
                    ORDER BY r, file_row_number""",
                    [market.slug, str(path), anchor['r'] if anchor else lower, anchor['r'] if anchor else lower,
                     anchor['n'] if anchor else -1,
                     tick['r'] if tick else -1, tick['n'] if tick else -1, upper])
                yield cursor, group
                return
            paths = [str(path) for _, path, _, _ in group]
            con.execute("CREATE TEMP TABLE windows(filename VARCHAR, lower_us BIGINT, upper_us BIGINT)")
            con.executemany("INSERT INTO windows VALUES (?,?,?)",
                            [(str(path), lower, upper) for _, path, lower, upper in group])
            anchors = {filename: (book, tick) for filename, book, tick in con.execute("""
                SELECT filename,
                    max(struct_pack(r := epoch_us(local_timestamp), n := file_row_number))
                        FILTER (WHERE event_type='book') AS book_anchor,
                    max(struct_pack(r := epoch_us(local_timestamp), n := file_row_number))
                        FILTER (WHERE event_type='tick_size_change') AS tick_anchor
                FROM read_parquet(?, filename=true, file_row_number=true) p
                JOIN windows w USING (filename)
                WHERE epoch_us(local_timestamp)<=w.lower_us
                GROUP BY filename""", [paths]).fetchall()}
            # Each file gets a small integer id in path order: fetching the long path string
            # with every row costs more than the rest of the row.
            con.execute("""CREATE TEMP TABLE bounds(filename VARCHAR, fid INTEGER, slug VARCHAR,
                anchor_r BIGINT, anchor_n BIGINT, tick_r BIGINT, tick_n BIGINT,
                upper_us BIGINT)""")
            ordered = sorted(group, key=lambda item: str(item[1]))
            bounds = []
            for fid, (_, path, lower, upper) in enumerate(ordered):
                anchor, tick = anchors.get(str(path), (None, None))
                bounds.append((str(path), fid, path.stem, anchor["r"] if anchor else lower,
                               anchor["n"] if anchor else -1,
                               tick["r"] if tick else -1, tick["n"] if tick else -1,
                               upper))
            con.executemany("INSERT INTO bounds VALUES (?,?,?,?,?,?,?,?)", bounds)
            cursor = con.execute("""SELECT market_slug IS NOT DISTINCT FROM b.slug AS same_market, event_type,
                    bid_prices, bid_sizes, ask_prices, ask_sizes,
                    pc_side, pc_price, pc_size, best_bid, best_ask, new_tick_size,
                    b.fid, file_row_number, epoch_us(local_timestamp) r,
                    epoch_us(timestamp) x
                FROM read_parquet(?, filename=true, file_row_number=true) p
                JOIN bounds b USING (filename)
                WHERE event_type IN ('book','price_change','tick_size_change')
                  AND (struct_pack(r := epoch_us(local_timestamp), n := file_row_number)
                        >= struct_pack(r := b.anchor_r, n := b.anchor_n)
                       OR (event_type='tick_size_change'
                           AND epoch_us(local_timestamp)=b.tick_r
                           AND file_row_number=b.tick_n))
                  AND epoch_us(local_timestamp)<b.upper_us
                ORDER BY r, b.fid, file_row_number""", [paths])
            yield cursor, ordered
        finally:
            if connection is None:
                close_duckdb(con, spill)

    def quote_events(self, monitoring_seconds_by_market=None, *, windows=None, inbound_us=0, files_per_stream=36):
        """Stream only the causally required L2 window for each market.

        ``windows`` maps a slug to (first decision time, last needed receipt time); without it the
        window is the final ``monitoring_seconds_by_market`` seconds up to market close.
        Each file starts at its last full snapshot available before the window,
        then retains every book update through its end. File groups bound
        cursor resources while ``heapq.merge`` restores global receipt order.
        """
        requested = []
        for market in self.markets:
            path = self.market_file(market, "l2")
            if path is None:
                continue
            if windows is not None:
                lower, upper = windows[market.slug]
            else:
                seconds = monitoring_seconds_by_market[market.slug]
                lower, upper = max(market.start_us, market.end_us - seconds * SECOND), market.end_us
            # Seed client state with everything after the last snapshot which
            # could have arrived by the first decision opportunity.
            lower -= inbound_us
            requested.append((market, path, lower, upper))

        def stream(group):
            with self._quote_cursor(group) as (cursor, ordered):
                root = self.root.resolve()
                files = [(market.slug, market.asset, self.source_key(path))
                         for market, path, _, _ in ordered]
                # Prices and sizes repeat heavily; convert each distinct value to Decimal once.
                values = _DecimalCache()
                number = values.__getitem__
                sides = {"BUY": "BUY", "SELL": "SELL", "buy": "BUY", "sell": "SELL"}
                while rows := cursor.fetchmany(16384):
                    for (same_market, event_type, bid_prices, bid_sizes, ask_prices, ask_sizes, side, price,
                         size, best_bid, best_ask, tick, fid, row_number, receipt, exchange) in rows:
                        if not same_market:
                            raise ValueError("File/row market mismatch")
                        slug, asset, source = files[fid]
                        if event_type == "price_change":
                            yield _delta_event(receipt, exchange, source, row_number, slug, asset,
                                               sides.get(side) or str(side).upper(), values[price], values[size],
                                               values[best_bid] if best_bid is not None else None,
                                               values[best_ask] if best_ask is not None else None)
                        elif event_type == "book":
                            yield Event(receipt, exchange, source, row_number, "book", slug, asset,
                                        snapshot_levels(bid_prices, bid_sizes, number, number),
                                        snapshot_levels(ask_prices, ask_sizes, number, number))
                        else:
                            yield Event(receipt, exchange, source, row_number, "tick", slug, asset,
                                        (), (), "", number(str(tick)))

        groups = [requested[i:i + files_per_stream]
                  for i in range(0, len(requested), files_per_stream)]
        streams = [stream(group) for group in groups]
        if self.venue_policy == "halt_envelopes":
            streams.append(iter(incident_events(self.markets)))
        yield from heapq.merge(*streams, key=lambda event: event.key)

    def lazy_book(self, market, *, inbound_us=0, connection=None, python_tails=False):
        """Reuse verified observations, loading the complete book only for new queries."""
        from .lazy_books import LazyBook

        path = self.market_file(market, "l2")
        if path is None:
            return None
        source = self.source_key(path)
        identity = {"source_sha256": self.sources[source], "reader_sha256": digest(Path(__file__)),
                    "market": market.slug, "start_us": market.start_us, "end_us": market.end_us,
                    "inbound_us": inbound_us}
        return LazyBook.from_source(
            lambda: self.quote_arrays(market, inbound_us=inbound_us,
                                      connection=connection() if callable(connection) else connection),
            market.tick, identity, python_tails=python_tails)

    @staticmethod
    def _quote_table(market, path, lower, upper):
        """`_quote_cursor` for one file, read with pyarrow: the same rows, columns, types and order.

        The newest book snapshot (and tick change) at or before `lower` anchors the window; rows run from it to
        `upper` (exclusive), ordered by receipt time and file row. One pyarrow read is about 5x faster than the
        two DuckDB scans, which were most of a replay's time when the book arrays are not cached."""
        import numpy as np
        import pyarrow as pa
        import pyarrow.compute as pc
        import pyarrow.parquet as pq

        raw = pq.read_table(path, columns=[
            "market_slug", "timestamp", "local_timestamp", "event_type", "bid_prices", "bid_sizes",
            "ask_prices", "ask_sizes", "pc_side", "pc_price", "pc_size", "best_bid", "best_ask",
            "new_tick_size"]).combine_chunks()
        receipt = raw["local_timestamp"].cast(pa.int64())
        r = pc.fill_null(receipt, np.iinfo(np.int64).max).to_numpy()
        has_r = pc.is_valid(receipt).to_numpy()
        n = np.arange(len(raw), dtype=np.int64)
        event = raw["event_type"]

        def is_kind(*names):
            return pc.fill_null(pc.is_in(event, value_set=pa.array(names, type=event.type)), False).to_numpy(
                zero_copy_only=False)

        is_book, is_tick = is_kind("book"), is_kind("tick_size_change")

        def newest(mask):
            hit = np.flatnonzero(mask & has_r & (r <= lower))
            if not len(hit):
                return None
            last = hit[np.lexsort((n[hit], r[hit]))[-1]]
            return int(r[last]), int(n[last])

        book, tick = newest(is_book), newest(is_tick)
        book_r, book_n = book if book else (lower, -1)
        tick_r, tick_n = tick if tick else (-1, -1)
        keep = (is_kind("book", "price_change", "tick_size_change") & has_r & (r < upper)
                & ((r > book_r) | ((r == book_r) & (n >= book_n))
                   | (is_tick & (r == tick_r) & (n == tick_n))))
        rows = np.flatnonzero(keep)
        rows = rows[np.lexsort((n[rows], r[rows]))]
        if len(rows) and rows[-1] - rows[0] + 1 == len(rows) and (np.diff(rows) == 1).all():
            part = raw.slice(int(rows[0]), len(rows))       # the usual case: one run of rows in file order
        else:
            part = raw.take(pa.array(rows, type=pa.int64()))
        doubles = pa.list_(pa.float64())
        return pa.table({
            "same_market": pc.fill_null(pc.equal(part["market_slug"], market.slug), False),
            "event_type": part["event_type"].cast(pa.string()),
            "bid_prices": part["bid_prices"].cast(doubles), "bid_sizes": part["bid_sizes"].cast(doubles),
            "ask_prices": part["ask_prices"].cast(doubles), "ask_sizes": part["ask_sizes"].cast(doubles),
            "pc_side": part["pc_side"].cast(pa.string()), "pc_price": part["pc_price"],
            "pc_size": part["pc_size"], "best_bid": part["best_bid"], "best_ask": part["best_ask"],
            "new_tick_size": part["new_tick_size"].cast(pa.string()),
            "fid": pa.array(np.zeros(len(rows), dtype=np.int32)),
            "file_row_number": pa.array(rows, type=pa.int64()),
            "r": pa.array(r[rows], type=pa.int64()),
            "x": part["timestamp"].cast(pa.int64()),
        })

    def quote_arrays(self, market, *, inbound_us=0, connection=None):
        """One market's exact quote window as packed arrays, without per-row Python events."""
        import numpy as np
        import pyarrow as pa
        import pyarrow.compute as pc
        from .input_cache import read_arrays, write_arrays

        path = self.market_file(market, "l2")
        if path is None:
            return None
        source = self.source_key(path)
        identity = {"kind": "pm_quote", "schema": 1, "code_sha256": digest(Path(__file__)),
                    "source_sha256": self.sources[source],
                    "market": market.slug, "start_us": market.start_us, "end_us": market.end_us,
                    "inbound_us": inbound_us}
        names = ("receipt_us", "exchange_us", "row", "kind", "side", "price", "size",
                 "best_bid", "best_ask", "tick", "bid_offsets", "bid_prices", "bid_sizes",
                 "ask_offsets", "ask_prices", "ask_sizes")
        cached = read_arrays(identity, names)
        if cached is not None:
            return cached
        table = self._quote_table(market, path, market.start_us - inbound_us, market.end_us)
        if not pc.all(table["same_market"]).as_py() and len(table):
            raise ValueError("File/row market mismatch")

        def numeric(name):
            column = pc.cast(table[name], pa.float64())
            return pc.fill_null(column, float("nan")).to_numpy(zero_copy_only=False)

        kinds = np.asarray(pc.index_in(table["event_type"], value_set=pa.array(
            ["price_change", "book", "tick_size_change"])).to_numpy(), dtype=np.int8)
        sides = pc.index_in(pc.utf8_upper(table["pc_side"]), value_set=pa.array(["BUY", "SELL"]))
        arrays = {
            "receipt_us": table["r"].to_numpy(), "exchange_us": table["x"].to_numpy(),
            "row": table["file_row_number"].to_numpy(), "kind": kinds,
            "side": np.asarray(pc.fill_null(sides, 2).to_numpy(), dtype=np.int8),
            "price": numeric("pc_price"), "size": numeric("pc_size"),
            "best_bid": numeric("best_bid"), "best_ask": numeric("best_ask"),
            "tick": numeric("new_tick_size"),
        }
        delta = kinds == 0
        for name in ("price", "size"):
            if not np.isfinite(arrays[name][delta]).all():
                raise ValueError("Invalid level delta decimal")
        for name in ("best_bid", "best_ask"):
            present = delta & pc.is_valid(table[name]).to_numpy()
            if not np.isfinite(arrays[name][present]).all():
                raise ValueError("Nonfinite decimal")
        if not np.isfinite(arrays["tick"][kinds == 2]).all():
            raise ValueError("Invalid tick change")
        for side in ("bid", "ask"):
            prices = table[f"{side}_prices"].combine_chunks()
            sizes = table[f"{side}_sizes"].combine_chunks()
            # Null arrays are allowed on delta/tick rows, never on a full snapshot.
            bad = pc.and_(pc.equal(table["event_type"], "book"),
                          pc.or_(pc.is_null(prices), pc.is_null(sizes)))
            if pc.any(bad).as_py():
                raise ValueError("Missing snapshot arrays")
            lengths = pc.fill_null(pc.list_value_length(prices), 0).to_numpy()
            if not np.array_equal(lengths, pc.fill_null(pc.list_value_length(sizes), 0).to_numpy()):
                raise ValueError("Invalid snapshot arrays")
            offsets = np.zeros(len(table) + 1, dtype=np.int64)
            np.cumsum(lengths, out=offsets[1:])
            arrays[f"{side}_offsets"] = offsets
            arrays[f"{side}_prices"] = pc.cast(pc.list_flatten(prices), pa.float64()).to_numpy()
            arrays[f"{side}_sizes"] = pc.cast(pc.list_flatten(sizes), pa.float64()).to_numpy()
            for name in (f"{side}_prices", f"{side}_sizes"):
                if not np.isfinite(arrays[name]).all():
                    raise ValueError("Nonfinite decimal")
        try:
            write_arrays(identity, arrays)
            return read_arrays(identity, names) or arrays
        except OSError:
            return arrays  # A checked raw read does not depend on cache storage.

    def _price_events(self, asset, feed, days):
        import numpy as np
        from .input_cache import read_arrays, write_arrays

        paths = [p for day in days if (p := self._price_file(asset, feed, day)) is not None]
        if not paths:
            return
        sources = [self.source_key(p) for p in paths]
        identity = {"kind": "reference_prices", "schema": 1, "code_sha256": digest(Path(__file__)),
                    "sources": [(name, self.sources[name]) for name in sources],
                    "asset": asset, "feed": feed, "start": self.policy.start_us, "end": self.policy.end_us,
                    "policy": type(self.policy).__name__}
        names = ("receipt", "exchange", "row", "file", "price", "version",
                 "expires", "has_expires", "valid_from", "has_valid_from")
        cached = read_arrays(identity, names)
        if cached is not None:
            for r, x, row, file, price, version, expires, has_expires, valid, has_valid in zip(
                    *(cached[name].tolist() for name in names)):
                yield Event(r, x, sources[file], row, feed, asset=asset, price=dec(price), version=version,
                            expires_us=expires if has_expires else None,
                            valid_from_us=valid if has_valid else None)
            return
        source_ids = {str(path): index for index, path in enumerate(paths)}
        values = {name: [] for name in names}
        for row in self._rows(paths, price=True):
            if not self.policy.price_observation(row["x"]):
                continue
            if not self.policy.start_us - PRICE_HISTORY_US <= row["r"] < self.policy.end_us:
                continue
            file = source_ids[row["filename"]]
            price = dec(row["price"]) / dec("1e18")
            packed = (row["r"], row["x"], row["file_row_number"], file, str(price), str(row["version"]),
                      row["expires_us"] or 0, row["expires_us"] is not None,
                      row["valid_from_us"] or 0, row["valid_from_us"] is not None)
            for name, value in zip(names, packed):
                values[name].append(value)
            yield Event(row["r"], row["x"], sources[file], row["file_row_number"], feed, asset=asset,
                        price=price, version=str(row["version"]),
                        expires_us=row["expires_us"], valid_from_us=row["valid_from_us"])
        arrays = {name: np.asarray(column, dtype=(str if name in {"price", "version"}
                                                  else bool if name.startswith("has_") else np.int64))
                  for name, column in values.items()}
        try:
            write_arrays(identity, arrays)
        except OSError:
            pass

    def _price_streams(self):
        first = (self.policy.start_us - PRICE_HISTORY_US if isinstance(self.policy, LocalDataPolicy)
                 else max(DEVELOPMENT_START, self.policy.start_us - PRICE_HISTORY_US))
        day = datetime.fromtimestamp(first / SECOND, timezone.utc).date()
        last = datetime.fromtimestamp((self.policy.end_us - 1) / SECOND, timezone.utc).date()
        days = []
        while day <= last:
            days.append(day.isoformat())
            day += timedelta(days=1)
        return [self._price_events(asset, feed, days)
                for asset in sorted({m.asset for m in self.markets}) for feed in ("spot", "twap60")]

    def reference_events(self):
        """Chainlink spot and TWAP60 reports of the policy window and PRICE_HISTORY_US before it, receipt order."""
        yield from heapq.merge(*self._price_streams(), key=lambda e: e.key)

    def events(self):
        # At most eight streaming cursors, independent of the number of markets.
        # Each projected sort is disk-spillable; no billion-row Python list.
        streams = [self._market_events("l2")]
        if self.include_trades:
            streams.append(self._market_events("trades"))
        if self.include_prices:
            streams.extend(self._price_streams())
        if self.venue_policy == "halt_envelopes":
            streams.append(iter(incident_events(self.markets)))
        yield from heapq.merge(*streams, key=lambda e: e.key)

    def labels(self, recovered: Path | None = None):
        import numpy as np
        from .input_cache import read_arrays, write_arrays

        for market in self.markets:
            self.market_file(market, "l2")
        recovery = ([Path(recovered)] if recovered else [])
        identity = {"kind": "settlement_labels", "schema": 1, "code_sha256": digest(Path(__file__)),
                    "markets": [market.slug for market in self.markets],
                    "sources": {name: sha for name, sha in self.sources.items()
                                if name.startswith(("polymarket/l2/", "polymarket/resolutions/"))},
                    "recovered": [(str(path.resolve()), digest(path)) for path in recovery]}
        names = ("market", "winner", "published", "has_published", "source")
        cached = read_arrays(identity, names)
        if cached is not None:
            return [Label(market, winner, published if known else None, source)
                    for market, winner, published, known, source in zip(
                        *(cached[name].tolist() for name in names))]
        labels = self._read_labels(recovered)
        arrays = {"market": np.asarray([label.market for label in labels], dtype=str),
                  "winner": np.asarray([label.winner_up for label in labels], dtype=bool),
                  "published": np.asarray([label.published_us or 0 for label in labels], dtype=np.int64),
                  "has_published": np.asarray([label.published_us is not None for label in labels], dtype=bool),
                  "source": np.asarray([label.source for label in labels], dtype=str)}
        try:
            write_arrays(identity, arrays)
        except OSError:
            pass
        return labels

    def _read_labels(self, recovered: Path | None = None):
        result = {}
        paths = []
        owners = {}
        for market in self.markets:
            path = self.market_file(market, "l2")
            if path is not None:
                paths.append(path)
                owners[str(path)] = (market, path)
        for row in self._rows(paths, labels_only=True) if paths else ():
            market, path = owners[row["filename"]]
            if row["event_type"] != "market_resolved" or row["winning_outcome"] is None:
                continue
            outcome = str(row["winning_outcome"]).lower()
            if outcome not in {"up", "down", "yes", "no"}:
                raise ValueError("Ambiguous official outcome")
            label = Label(market.slug, outcome in {"up", "yes"}, row["r"],
                          f"pmdata:{path.name}:{row['file_row_number']}")
            if market.slug in result and result[market.slug].winner_up != label.winner_up:
                raise ValueError("Conflicting official labels")
            if market.slug not in result or label.published_us < result[market.slug].published_us:
                result[market.slug] = label
        recovery_paths = sorted(self._resolution_paths) + ([Path(recovered)] if recovered else [])
        market_slugs = {market.slug for market in self.markets}
        for recovery_path in recovery_paths:
            if recovery_path in self._resolution_paths:
                if digest(recovery_path) != self.sources[str(recovery_path.relative_to(self.root.resolve()))]:
                    raise ValueError('Settlement labels changed during simulation')
            raw = json.loads(recovery_path.read_text())
            for row in raw["labels"]:
                if row["slug"] not in market_slugs:
                    continue
                winner_up = validated_official_winner_up(row)
                label = Label(row["slug"], winner_up, None, f"recovered:{digest(recovery_path)}")
                if row["slug"] in result and result[row["slug"]].winner_up != label.winner_up:
                    raise ValueError("Recovered/raw label disagreement")
                result.setdefault(row["slug"], label)
        return list(result.values())


def prepare(reader: PMDataReader, output: Path, recovered: Path | None = None, *, min_free_bytes=10 * 1024**3):
    output = Path(output)
    output.mkdir(parents=True, exist_ok=False)
    count = 0
    with deterministic_gzip(output / "events.jsonl.gz") as stream:
        for event in reader.events():
            if count % 100_000 == 0 and shutil.disk_usage(output).free < min_free_bytes:
                raise OSError("Stopped normalization to preserve the configured free-space reserve")
            stream.write(json.dumps(asdict(event), default=json_value, separators=(",", ":")) + "\n")
            count += 1
    labels = reader.labels(recovered)
    write_json(output / "labels.json", labels)
    manifest = {"version": 1, "scope": "development", "start_us": reader.policy.start_us,
                "end_us": reader.policy.end_us, "markets": reader.markets, "events": count,
                "events_sha256": digest(output / "events.jsonl.gz"), "labels_sha256": digest(output / "labels.json"),
                "source_hashes": reader.sources, "missing_files": sorted(set(reader.missing)),
                "venue_policy": reader.venue_policy,
                "venue_note": "Conservative incident envelopes are assumptions, not exact venue-state history; book_only is a separate diagnostic.",
                "configuration_provenance": "Market tick/min_size are declared initial assumptions; tick changes are causal events."}
    write_json(output / "manifest.json", manifest)
    return manifest


class Dataset:
    def __init__(self, path: Path):
        self.path = Path(path)
        raw = json.loads((self.path / "manifest.json").read_text())
        if raw.get("version") != 1 or raw.get("scope") != "development":
            raise PermissionError("Only guarded development bundles can be opened")
        self.policy = DevelopmentPolicy(raw["start_us"], raw["end_us"])
        self.markets = [Market(**{**m, "tick": dec(m["tick"]), "min_size": dec(m["min_size"])}) for m in raw["markets"]]
        for market in self.markets:
            self.policy.market(market)
            expected = market_from_slug(market.slug)
            if (market.asset, market.start_us, market.end_us) != (expected.asset, expected.start_us, expected.end_us):
                raise ValueError("Normalized market identity/lifecycle mismatch")
        self.manifest = raw
        # Guard metadata before hashing/opening the actual event and label files.
        for name, key in (("events.jsonl.gz", "events_sha256"), ("labels.json", "labels_sha256")):
            p = self.policy.path(self.path, self.path / name)
            if digest(p) != raw[key]:
                raise ValueError(f"Normalized checksum mismatch: {name}")

    def events(self):
        previous = None
        with gzip.open(self.path / "events.jsonl.gz", "rt") as stream:
            for line in stream:
                raw = json.loads(line)
                for name in ("price", "size", "best_bid", "best_ask"):
                    if raw.get(name) is not None:
                        raw[name] = dec(raw[name])
                for name in ("bids", "asks"):
                    raw[name] = tuple((dec(p), dec(q)) for p, q in raw[name])
                event = Event(**raw)
                if previous is not None and event.key <= previous:
                    raise ValueError("Events must be strictly ordered by receipt/source/row identity")
                previous = event.key
                yield event

    def labels(self):
        return [Label(**raw) for raw in json.loads((self.path / "labels.json").read_text())]
