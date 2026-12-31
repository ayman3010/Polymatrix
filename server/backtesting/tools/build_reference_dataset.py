"""Build causal spot, official TWAP, and reconstructed TWAP reference tables."""

from __future__ import annotations

import argparse
import hashlib
import json
import tempfile
from collections import deque
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd


SECOND = 1_000_000
RTDS_COLUMNS = """{
symbol:'VARCHAR', source_symbol:'VARCHAR', stream:'VARCHAR', source:'VARCHAR',
topic:'VARCHAR', window_seconds:'INTEGER', timestamp:'BIGINT',
published_timestamp:'BIGINT', received_timestamp:'BIGINT', value:'DOUBLE',
full_accuracy_value:'VARCHAR'
}"""


def sql_path(path: Path) -> str:
    return str(path).replace("'", "''")


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def proxy_series(
    times: np.ndarray,
    available: np.ndarray,
    prices: np.ndarray,
    events: np.ndarray,
    window_seconds: int,
    max_gap_us: int,
) -> tuple[np.ndarray, np.ndarray]:
    """Piecewise-constant TWAP and its conservative availability time."""
    values = np.full(len(events), np.nan)
    ready = np.full(len(events), -1, dtype=np.int64)
    if len(times) < 2 or not len(events):
        return values, ready

    gaps = np.diff(times)
    islands = np.concatenate(([0], np.cumsum(gaps > max_gap_us))).astype(np.int64)
    cumulative = np.zeros(len(times), dtype=np.float64)
    cumulative[1:] = np.cumsum(prices[:-1] * gaps)

    starts = events - window_seconds * SECOND
    left = np.searchsorted(times, starts, side="right") - 1
    right = np.searchsorted(times, events, side="right") - 1
    valid = (left >= 0) & (right >= 0)
    safe_left = np.maximum(left, 0)
    safe_right = np.maximum(right, 0)
    valid &= islands[safe_left] == islands[safe_right]
    valid &= starts - times[safe_left] <= max_gap_us
    valid &= events - times[safe_right] <= max_gap_us

    start_integral = cumulative[safe_left] + prices[safe_left] * (
        starts - times[safe_left]
    )
    end_integral = cumulative[safe_right] + prices[safe_right] * (
        events - times[safe_right]
    )
    values[valid] = (end_integral[valid] - start_integral[valid]) / (
        window_seconds * SECOND
    )

    maximums: deque[int] = deque()
    added = -1
    for output_index, (lo, hi) in enumerate(zip(left, right)):
        if lo < 0 or hi < lo:
            continue
        while added < hi:
            added += 1
            while maximums and available[maximums[-1]] <= available[added]:
                maximums.pop()
            maximums.append(added)
        while maximums and maximums[0] < lo:
            maximums.popleft()
        if valid[output_index] and maximums:
            ready[output_index] = int(available[maximums[0]])
    return values, ready


def causal_indices(
    event_us: np.ndarray, available_us: np.ndarray, decisions: np.ndarray
) -> np.ndarray:
    """Latest event that was available at each decision."""
    result = np.full(len(decisions), -1, dtype=np.int64)
    if not len(event_us):
        return result
    order = np.argsort(available_us, kind="stable")
    cursor = 0
    best = -1
    for output_index, decision in enumerate(decisions):
        while cursor < len(order) and available_us[order[cursor]] <= decision:
            candidate = int(order[cursor])
            if event_us[candidate] <= decision and (
                best < 0
                or (event_us[candidate], available_us[candidate])
                > (event_us[best], available_us[best])
            ):
                best = candidate
            cursor += 1
        result[output_index] = best
    return result


def attach(
    frame: pd.DataFrame,
    prefix: str,
    decisions: np.ndarray,
    event_us: np.ndarray,
    available_us: np.ndarray,
    prices: np.ndarray,
    max_age_us: int,
    sources: np.ndarray | None = None,
) -> None:
    if not len(event_us):
        frame[f"{prefix}_price"] = np.nan
        frame[f"{prefix}_event_us"] = -1
        frame[f"{prefix}_available_us"] = -1
        frame[f"{prefix}_age_us"] = -1
        frame[f"{prefix}_valid"] = False
        if sources is not None:
            frame[f"{prefix}_source"] = None
        return
    indices = causal_indices(event_us, available_us, decisions)
    found = indices >= 0
    safe = np.maximum(indices, 0)
    ages = np.where(found, decisions - event_us[safe], -1)
    valid = found & (ages <= max_age_us)
    frame[f"{prefix}_price"] = np.where(valid, prices[safe], np.nan)
    frame[f"{prefix}_event_us"] = np.where(valid, event_us[safe], -1)
    frame[f"{prefix}_available_us"] = np.where(valid, available_us[safe], -1)
    frame[f"{prefix}_age_us"] = np.where(valid, ages, -1)
    frame[f"{prefix}_valid"] = valid
    if sources is not None:
        frame[f"{prefix}_source"] = np.where(valid, sources[safe], None)


def normalize_rtds(connection: duckdb.DuckDBPyConnection, source: Path, out: Path) -> None:
    query = f"""
        copy (
          select
            case
              when source_symbol is not null then split_part(lower(source_symbol), '/', 1)
              else replace(replace(lower(symbol), 'usdt', ''), 'usd', '')
            end as asset,
            case when topic = 'crypto_prices_chainlink' then 'spot' else 'twap' end as feed,
            case
              when topic = 'crypto_prices_twap_thirty' then 30
              when topic = 'crypto_prices_twap_sixty' then 60
              else null
            end as window_seconds,
            timestamp * 1000 as event_us,
            greatest(
              timestamp,
              coalesce(published_timestamp, timestamp),
              coalesce(received_timestamp, published_timestamp, timestamp)
            ) * 1000 as available_us,
            coalesce(try_cast(full_accuracy_value as decimal(38, 0)) / 1000000000000000000,
                     value) as price
          from read_json('{sql_path(source)}', format='newline_delimited', ignore_errors=true,
                         maximum_object_size=10000000, columns={RTDS_COLUMNS})
          where topic in ('crypto_prices_chainlink',
                          'crypto_prices_twap_thirty',
                          'crypto_prices_twap_sixty')
            and timestamp is not null and value > 0
        ) to '{sql_path(out)}' (format parquet, compression zstd)
    """
    connection.execute(query)


def load_archive(
    connection: duckdb.DuckDBPyConnection,
    root: Path,
    asset: str,
    day: date,
) -> pd.DataFrame:
    paths = []
    for selected in (day - timedelta(days=1), day):
        path = root / f"{asset}usd_{selected.isoformat()}.parquet"
        if path.exists():
            paths.append(str(path))
    if not paths:
        return pd.DataFrame(columns=["event_us", "available_us", "price", "source"])
    conflict = connection.execute(
        """select count(*) from (
             select timestamp_us from read_parquet(?) group by timestamp_us
             having count(distinct price) > 1
           )""",
        [paths],
    ).fetchone()[0]
    if conflict:
        raise ValueError(f"Conflicting duplicate archive prices for {asset} {day}")
    return connection.execute(
        """select timestamp_us as event_us,
                  min(greatest(timestamp_us, server_timestamp_us, local_timestamp_us)) as available_us,
                  first(cast(price as double)) as price,
                  'chainlink_archive' as source
           from read_parquet(?)
           group by timestamp_us order by timestamp_us""",
        [paths],
    ).fetchdf()


def load_rtds(
    connection: duckdb.DuckDBPyConnection,
    normalized: Path,
    asset: str,
    day_start_us: int,
    day_end_us: int,
) -> pd.DataFrame:
    return connection.execute(
        """select asset, feed, window_seconds, event_us, min(available_us) available_us,
                  arg_min(price, available_us) price
           from read_parquet(?)
           where asset = ? and event_us >= ? and event_us < ?
           group by asset, feed, window_seconds, event_us
           order by event_us""",
        [str(normalized), asset, day_start_us - 60 * SECOND, day_end_us],
    ).fetchdf()


def date_range(start: date, end: date):
    current = start
    while current < end:
        yield current
        current += timedelta(days=1)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--spot-root", type=Path, default=Path.home() / "Downloads/crypto_prices_history")
    parser.add_argument(
        "--rtds-log",
        type=Path,
        default=Path("server/backtesting/data/sources/chainlink_rtds_remote/2026-09-10T2247Z/crypto_price_updates.log"),
    )
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--start", type=date.fromisoformat, default=date(2026, 4, 2))
    parser.add_argument("--end", type=date.fromisoformat, default=date(2026, 9, 11), help="Exclusive UTC date")
    parser.add_argument("--assets", nargs="+", choices=["btc", "eth", "sol", "xrp"], default=["btc", "eth", "sol", "xrp"])
    parser.add_argument("--cadence-seconds", type=int, default=5)
    parser.add_argument("--max-gap-seconds", type=int, default=3)
    args = parser.parse_args()
    destination = args.out
    partial = destination.with_name(destination.name + ".partial")
    if destination.exists() or partial.exists():
        raise ValueError("Output exists; use a new immutable dataset directory")
    if args.start >= args.end or args.cadence_seconds < 1 or args.max_gap_seconds < 1:
        raise ValueError("Invalid date range or cadence")
    partial.mkdir(parents=True)
    args.out = partial

    connection = duckdb.connect()
    counts: dict[str, int] = {}
    errors: dict[str, dict[str, float | int | None]] = {}
    error_samples: dict[str, list[np.ndarray]] = {
        f"{asset}_twap{window}": []
        for asset in args.assets
        for window in (30, 60)
    }
    output_files = []
    with tempfile.TemporaryDirectory(prefix="reference-rtds-") as temporary:
        normalized_rtds = Path(temporary) / "rtds.parquet"
        normalize_rtds(connection, args.rtds_log, normalized_rtds)
        for asset in args.assets:
            asset_rows = 0
            for day in date_range(args.start, args.end):
                day_start = int(datetime.combine(day, datetime.min.time(), timezone.utc).timestamp() * SECOND)
                day_end = day_start + 86400 * SECOND
                archive = load_archive(connection, args.spot_root, asset, day)
                rtds = load_rtds(connection, normalized_rtds, asset, day_start, day_end)
                rtds_spot = rtds[rtds.feed == "spot"]
                if not rtds_spot.empty:
                    rtds_spot = rtds_spot[["event_us", "available_us", "price"]].copy()
                    rtds_spot["source"] = "polymarket_rtds_chainlink"
                spot_parts = [part for part in (archive, rtds_spot) if not part.empty]
                spot = pd.concat(spot_parts, ignore_index=True) if spot_parts else archive
                if spot.empty:
                    continue
                spot = spot.sort_values(["event_us", "source"]).drop_duplicates("event_us", keep="last")
                times = spot.event_us.to_numpy(dtype=np.int64)
                available = spot.available_us.to_numpy(dtype=np.int64)
                prices = spot.price.to_numpy(dtype=float)
                sources = spot.source.to_numpy(dtype=object)

                internal = np.arange(day_start, day_end, SECOND, dtype=np.int64)
                decisions = np.arange(
                    day_start, day_end, args.cadence_seconds * SECOND, dtype=np.int64
                )
                frame = pd.DataFrame({"asset": asset, "decision_us": decisions})
                attach(frame, "spot", decisions, times, available, prices,
                       args.max_gap_seconds * SECOND, sources)

                for window in (30, 60):
                    proxy_values, proxy_available = proxy_series(
                        times, available, prices, internal, window,
                        args.max_gap_seconds * SECOND,
                    )
                    proxy_valid = proxy_available >= 0
                    attach(
                        frame,
                        f"twap{window}_proxy",
                        decisions,
                        internal[proxy_valid],
                        proxy_available[proxy_valid],
                        proxy_values[proxy_valid],
                        args.max_gap_seconds * SECOND,
                    )
                    official = rtds[(rtds.feed == "twap") & (rtds.window_seconds == window)]
                    attach(
                        frame,
                        f"twap{window}_official",
                        decisions,
                        official.event_us.to_numpy(dtype=np.int64),
                        official.available_us.to_numpy(dtype=np.int64),
                        official.price.to_numpy(dtype=float),
                        args.max_gap_seconds * SECOND,
                    )

                frame = frame[
                    frame[["spot_valid", "twap30_official_valid", "twap60_official_valid"]]
                    .any(axis=1)
                ].copy()
                if frame.empty:
                    continue
                frame.insert(1, "date", day.isoformat())
                for window in (30, 60):
                    proxy = f"twap{window}_proxy_price"
                    official = f"twap{window}_official_price"
                    selected = frame[frame[proxy].notna() & frame[official].notna()]
                    if not selected.empty:
                        error_samples[f"{asset}_twap{window}"].append(
                            ((selected[proxy] / selected[official] - 1) * 10_000).to_numpy()
                        )
                output = args.out / f"{asset}_{day.isoformat()}.parquet"
                connection.register("daily_reference", frame)
                connection.execute(
                    f"copy daily_reference to '{sql_path(output)}' "
                    "(format parquet, compression zstd)",
                )
                connection.unregister("daily_reference")
                output_files.append(
                    {"file": output.name, "rows": len(frame), "sha256": sha256(output)}
                )
                asset_rows += len(frame)
            counts[asset] = asset_rows

        for asset in args.assets:
            for window in (30, 60):
                key = f"{asset}_twap{window}"
                if not error_samples[key]:
                    errors[key] = {"n": 0, "mae_bps": None, "p95_abs_bps": None}
                    continue
                relative_bps = np.concatenate(error_samples[key])
                absolute_bps = np.abs(relative_bps)
                errors[key] = {
                    "n": len(relative_bps),
                    "mean_bps": float(np.mean(relative_bps)),
                    "mae_bps": float(np.mean(absolute_bps)),
                    "p95_abs_bps": float(np.quantile(absolute_bps, 0.95)),
                    "max_abs_bps": float(np.max(absolute_bps)),
                }

    archive_inputs = []
    for asset in args.assets:
        for day in date_range(args.start, args.end):
            path = args.spot_root / f"{asset}usd_{day.isoformat()}.parquet"
            if path.exists():
                archive_inputs.append({"file": str(path), "sha256": sha256(path)})
    manifest = {
        "format_version": 1,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "kind": "unified_chainlink_reference",
        "start": args.start.isoformat(),
        "end_exclusive": args.end.isoformat(),
        "assets": args.assets,
        "cadence_seconds": args.cadence_seconds,
        "max_gap_seconds": args.max_gap_seconds,
        "spot_root": str(args.spot_root),
        "spot_files": archive_inputs,
        "rtds_log": str(args.rtds_log),
        "rtds_sha256": sha256(args.rtds_log),
        "rows_by_asset": counts,
        "proxy_vs_official": errors,
        "files": output_files,
        "semantics": {
            "proxy": "piecewise-constant rolling average of Chainlink spot",
            "official": "Polymarket RTDS Chainlink TWAP topic",
            "causality": "event_us and available_us must both be <= decision_us",
            "missing": "null; no interpolation across gaps",
        },
    }
    (args.out / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    args.out.rename(destination)
    print(json.dumps({"rows_by_asset": counts, "proxy_vs_official": errors}, indent=2))


if __name__ == "__main__":
    main()
