#!/usr/bin/env python3
"""Export one PMData market, or its Chainlink spot and TWAP, to CSV."""

from __future__ import annotations

import argparse
import datetime as dt
from pathlib import Path
import re


DEFAULT_ROOT = Path("server/backtesting/data/pmdata")
DEFAULT_OUTPUT = Path("server/backtesting/data/samples")
SLUG_RE = re.compile(
    r"^(?P<coin>[a-z0-9]+)-updown-(?P<timeframe>5m|15m|1h)-(?P<epoch>[0-9]+)$"
)
PRICE_SCALE = 10**18


def parse_slug(slug: str):
    match = SLUG_RE.fullmatch(slug)
    if not match:
        raise SystemExit("slug must look like btc-updown-5m-1786704000")
    start = dt.datetime.fromtimestamp(int(match["epoch"]), dt.timezone.utc)
    minutes = {"5m": 5, "15m": 15, "1h": 60}[match["timeframe"]]
    return match["coin"], match["timeframe"], start, start + dt.timedelta(minutes=minutes)


def market_path(root: Path, slug: str) -> Path:
    coin, timeframe, start, _end = parse_slug(slug)
    return root / "polymarket" / "l2" / coin / timeframe / start.date().isoformat() / f"{slug}.parquet"


def chainlink_paths(root: Path, slug: str, feed: str, start: dt.datetime, end: dt.datetime) -> list[Path]:
    coin, _timeframe, _market_start, _market_end = parse_slug(slug)
    pair = f"{coin.upper()}USD"
    last = end - dt.timedelta(microseconds=1)
    days = {start.date(), last.date()}
    return [root / "chainlink" / feed / pair / f"{day.isoformat()}.parquet" for day in sorted(days)]


def sql_path(path: Path) -> str:
    return "'" + str(path).replace("'", "''") + "'"


def export_query(connection, query: str, params: list, destination: Path) -> int:
    destination.parent.mkdir(parents=True, exist_ok=True)
    connection.execute(
        f"COPY ({query}) TO {sql_path(destination)} (HEADER, FORMAT CSV)",
        params,
    )
    return connection.execute("SELECT count(*) FROM read_csv(?)", [str(destination)]).fetchone()[0]


def output_dir(path: Path) -> Path:
    if path.suffix.lower() == ".csv" or (path.exists() and not path.is_dir()):
        raise SystemExit(f"--output must be a folder: {path}")
    path.mkdir(parents=True, exist_ok=True)
    return path


def earlier_market_paths(root: Path, slug: str, lead_minutes: int) -> tuple[list[Path], dt.datetime, dt.datetime]:
    """Prior market files that cover the lead window, plus the naive UTC window bounds."""
    coin, timeframe, market_start, _end = parse_slug(slug)
    minutes = {"5m": 5, "15m": 15, "1h": 60}[timeframe]
    step = dt.timedelta(minutes=minutes)
    window_start = market_start - dt.timedelta(minutes=lead_minutes)
    paths = []
    cursor = market_start - step
    while cursor + step > window_start:
        epoch = int(cursor.timestamp())
        prior = f"{coin}-updown-{timeframe}-{epoch}"
        path = market_path(root, prior)
        if not path.is_file():
            raise SystemExit(f"Market parquet not found: {path}")
        paths.append(path)
        cursor -= step
    # Parquet timestamps are UTC wall times. DuckDB shifts aware values into the local zone.
    return list(reversed(paths)), window_start.replace(tzinfo=None), market_start.replace(tzinfo=None)


def export_market(connection, root: Path, slug: str, output: Path, lead_minutes: int) -> Path:
    source = market_path(root, slug)
    if not source.is_file():
        raise SystemExit(f"Market parquet not found: {source}")
    destination = output / f"{slug}.market.csv"
    earlier, window_start, market_start = earlier_market_paths(root, slug, lead_minutes)
    if earlier:
        rows = export_query(
            connection,
            """
            SELECT * FROM read_parquet(?)
            WHERE timestamp >= ? AND timestamp < ?
            UNION ALL BY NAME
            SELECT * FROM read_parquet(?)
            ORDER BY timestamp, local_timestamp
            """,
            [[str(path) for path in earlier], window_start, market_start, str(source)],
            destination,
        )
    else:
        rows = export_query(connection, "SELECT * FROM read_parquet(?)", [str(source)], destination)
    print(f"{destination} ({rows} rows)")
    return destination


def export_chainlink(connection, root: Path, slug: str, output: Path, feed: str, filename: str,
                     start: dt.datetime, end: dt.datetime) -> None:
    paths = chainlink_paths(root, slug, feed, start, end)
    present = [path for path in paths if path.is_file()]
    if not present:
        raise SystemExit(f"Chainlink {feed} parquet not found for " + ", ".join(str(path) for path in paths))
    destination = output / filename
    rows = export_query(
        connection,
        f"""
        SELECT observationsTimestamp, receiveMicrosecondTimestamp,
               try_cast(price AS DOUBLE) / {PRICE_SCALE} AS price,
               try_cast(bid AS DOUBLE) / {PRICE_SCALE} AS bid,
               try_cast(ask AS DOUBLE) / {PRICE_SCALE} AS ask,
               validFromTimestamp, expiresAt, version,
               price AS price_raw, bid AS bid_raw, ask AS ask_raw
        FROM read_parquet(?)
        WHERE observationsTimestamp >= ? AND observationsTimestamp < ?
        ORDER BY observationsTimestamp, receiveMicrosecondTimestamp
        """,
        [[str(path) for path in present], start, end],
        destination,
    )
    print(f"{destination} ({rows} rows)")


def export_prices(connection, root: Path, slug: str, output: Path, lead_minutes: int) -> None:
    _coin, _timeframe, market_start, end = parse_slug(slug)
    # Parquet timestamps are UTC wall times. DuckDB shifts aware values into the local zone.
    start = (market_start - dt.timedelta(minutes=lead_minutes)).replace(tzinfo=None)
    end = end.replace(tzinfo=None)
    export_chainlink(connection, root, slug, output, "spot", f"{slug}.spot.csv", start, end)
    export_chainlink(connection, root, slug, output, "twap60", f"{slug}.twap.csv", start, end)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("slug", help="Market slug, for example btc-updown-5m-1786704000")
    parser.add_argument(
        "--prices",
        action="store_true",
        help="Also write the Chainlink spot and TWAP CSVs in the output folder",
    )
    parser.add_argument(
        "--lead-minutes", type=int, default=5,
        help="Minutes before the market opens to include in the market, spot, and TWAP CSVs. Default: 5",
    )
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    parser.add_argument(
        "-o", "--output", type=Path, default=DEFAULT_OUTPUT,
        help="Folder for the CSV files. Writes {slug}.market.csv, and with --prices also "
             "{slug}.spot.csv and {slug}.twap.csv. "
             f"Default: {DEFAULT_OUTPUT}",
    )
    args = parser.parse_args()
    if args.lead_minutes < 0:
        parser.error("--lead-minutes must be zero or greater")
    folder = output_dir(args.output)

    import duckdb

    connection = duckdb.connect(config={"memory_limit": "512MB", "threads": "1"})
    try:
        export_market(connection, args.root, args.slug, folder, args.lead_minutes)
        if args.prices:
            export_prices(connection, args.root, args.slug, folder, args.lead_minutes)
    finally:
        connection.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
