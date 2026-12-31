#!/usr/bin/env python3
"""
Build a crypto dataset from timestamped price data.

The script:
- reads a CSV with at least `timestamp` and `value`
- sorts rows by timestamp
- drops duplicate timestamps
- splits the series into islands using `--max-gap-ms`
- for each island, builds 5-minute windows aligned to UTC clock boundaries
- computes DQV from the previous 5-minute window of prices
- concatenates all island-level windows into one CSV
"""
import argparse
import bisect
import csv
import math
from pathlib import Path

try:
    import pandas as pd
except ModuleNotFoundError:  # pragma: no cover - environment-dependent
    pd = None


FIVE_MINUTES_MS = 5 * 60 * 1000
OUTPUT_COLUMNS = [
    "start_timestamp",
    "end_timestamp",
    "strike_price",
    "end_price",
    "prev_5min_log_return",
    "pre_10_session_returns",
    "dqv",
    "resolution",
]


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Build a fixed-step crypto dataset from CSV price data"
    )
    parser.add_argument(
        "input_csv",
        type=Path,
        help="Path to the source CSV",
    )
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        default=None,
        help=(
            "Output CSV path. "
            "If omitted, writes to <input_csv_stem>_5m_dataset.csv in the same directory."
        ),
    )
    parser.add_argument(
        "--timestamp-column",
        default="timestamp",
        help="Timestamp column name",
    )
    parser.add_argument(
        "--price-column",
        default="value",
        help="Price column name",
    )
    parser.add_argument(
        "--max-gap-ms",
        type=int,
        default=300_000,
        help="Maximum allowed gap inside one island",
    )
    parser.add_argument(
        "--step-seconds",
        type=int,
        default=300,
        help="Stride between start timestamps, in seconds",
    )
    return parser.parse_args()


def default_output_path(input_csv: Path) -> Path:
    return input_csv.with_name(f"{input_csv.stem}_5m_dataset.csv")


def load_and_clean_rows(
    path: Path,
    timestamp_column: str,
    price_column: str,
) -> tuple[object, int]:
    if pd is None:
        return load_and_clean_rows_stdlib(path, timestamp_column, price_column)
    return load_and_clean_rows_pandas(path, timestamp_column, price_column)


def load_and_clean_rows_pandas(
    path: Path,
    timestamp_column: str,
    price_column: str,
) -> tuple["pd.DataFrame", int]:
    dataframe = pd.read_csv(path, usecols=[timestamp_column, price_column])
    dataframe[timestamp_column] = pd.to_numeric(
        dataframe[timestamp_column], errors="coerce"
    )
    dataframe[price_column] = pd.to_numeric(dataframe[price_column], errors="coerce")
    dataframe = dataframe.dropna(subset=[timestamp_column, price_column]).copy()
    dataframe[timestamp_column] = dataframe[timestamp_column].astype("int64")
    dataframe[price_column] = dataframe[price_column].astype("float64")

    dataframe = dataframe.sort_values(timestamp_column).reset_index(drop=True)
    duplicate_mask = dataframe.duplicated(subset=[timestamp_column], keep="first")
    dropped_duplicates = int(duplicate_mask.sum())
    dataframe = dataframe.loc[~duplicate_mask].reset_index(drop=True)

    return dataframe, dropped_duplicates


def load_and_clean_rows_stdlib(
    path: Path,
    timestamp_column: str,
    price_column: str,
) -> tuple[list[tuple[int, float]], int]:
    rows: list[tuple[int, float]] = []

    with path.open(newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        if reader.fieldnames is None:
            raise ValueError(f"{path} has no CSV header")

        for row in reader:
            timestamp_text = row.get(timestamp_column, "")
            price_text = row.get(price_column, "")
            try:
                timestamp = int(timestamp_text)
                price = float(price_text)
            except ValueError:
                continue
            rows.append((timestamp, price))

    rows.sort(key=lambda item: item[0])

    cleaned_rows: list[tuple[int, float]] = []
    dropped_duplicates = 0
    previous_timestamp: int | None = None

    for timestamp, price in rows:
        if previous_timestamp is not None and timestamp == previous_timestamp:
            dropped_duplicates += 1
            continue
        cleaned_rows.append((timestamp, price))
        previous_timestamp = timestamp

    return cleaned_rows, dropped_duplicates


def find_islands(
    dataframe: object,
    timestamp_column: str,
    max_gap_ms: int,
) -> list[tuple[int, int]]:
    if pd is None:
        return find_islands_stdlib(dataframe, max_gap_ms)
    return find_islands_pandas(dataframe, timestamp_column, max_gap_ms)


def find_islands_pandas(
    dataframe: "pd.DataFrame",
    timestamp_column: str,
    max_gap_ms: int,
) -> list[tuple[int, int]]:
    if dataframe.empty:
        return []

    timestamps = dataframe[timestamp_column].tolist()
    islands: list[tuple[int, int]] = []
    start_index = 0

    for index in range(1, len(timestamps)):
        if timestamps[index] - timestamps[index - 1] > max_gap_ms:
            islands.append((start_index, index - 1))
            start_index = index

    islands.append((start_index, len(timestamps) - 1))
    return islands


def find_islands_stdlib(
    rows: list[tuple[int, float]],
    max_gap_ms: int,
) -> list[tuple[int, int]]:
    if not rows:
        return []

    islands: list[tuple[int, int]] = []
    start_index = 0

    for index in range(1, len(rows)):
        if rows[index][0] - rows[index - 1][0] > max_gap_ms:
            islands.append((start_index, index - 1))
            start_index = index

    islands.append((start_index, len(rows) - 1))
    return islands


def ceil_to_boundary(timestamp_ms: int, step_ms: int) -> int:
    remainder = timestamp_ms % step_ms
    if remainder == 0:
        return timestamp_ms
    return timestamp_ms + (step_ms - remainder)


def calculate_dqv(window_prices: list[float]) -> float:
    dqv = 0.0
    for index in range(len(window_prices) - 1):
        delta = window_prices[index + 1] - window_prices[index]
        if delta > 0:
            sign = 1.0
        elif delta < 0:
            sign = -1.0
        else:
            sign = 0.0
        dqv += (delta * delta) * sign
    return dqv


def calculate_log_return(start_price: float, end_price: float) -> float:
    return math.log(end_price / start_price)


def add_previous_10_session_returns(
    island_rows: list[dict[str, float | int]],
) -> list[dict[str, float | int]]:
    if len(island_rows) <= 10:
        return []

    enriched_rows: list[dict[str, float | int]] = []
    rolling_sum = sum(
        float(row["prev_5min_log_return"]) for row in island_rows[:10]
    )

    for index in range(10, len(island_rows)):
        row = dict(island_rows[index])
        row["pre_10_session_returns"] = rolling_sum / 10.0
        enriched_rows.append(row)

        rolling_sum += float(island_rows[index]["prev_5min_log_return"])
        rolling_sum -= float(island_rows[index - 10]["prev_5min_log_return"])

    return enriched_rows


def build_dataset_rows(
    dataframe: object,
    islands: list[tuple[int, int]],
    timestamp_column: str,
    price_column: str,
    step_ms: int,
) -> tuple[object, list[tuple[int, int, int, int]]]:
    if pd is None:
        return build_dataset_rows_stdlib(dataframe, islands, step_ms)
    return build_dataset_rows_pandas(
        dataframe, islands, timestamp_column, price_column, step_ms
    )


def build_dataset_rows_pandas(
    dataframe: "pd.DataFrame",
    islands: list[tuple[int, int]],
    timestamp_column: str,
    price_column: str,
    step_ms: int,
) -> tuple["pd.DataFrame", list[tuple[int, int, int, int]]]:
    timestamps = dataframe[timestamp_column].tolist()
    prices = dataframe[price_column].tolist()
    price_by_timestamp = dict(zip(timestamps, prices))

    dataset_rows: list[dict[str, float | int]] = []
    island_summaries: list[tuple[int, int, int, int]] = []

    for island_number, (start_index, end_index) in enumerate(islands, start=1):
        island_timestamps = timestamps[start_index : end_index + 1]
        island_prices = prices[start_index : end_index + 1]
        island_start = island_timestamps[0]
        island_end = island_timestamps[-1]
        interval_start = ceil_to_boundary(island_start + FIVE_MINUTES_MS, step_ms)
        island_dataset_rows: list[dict[str, float | int]] = []

        while interval_start + FIVE_MINUTES_MS <= island_end:
            interval_end = interval_start + FIVE_MINUTES_MS
            previous_window_start = interval_start - FIVE_MINUTES_MS

            previous_start_price = price_by_timestamp.get(previous_window_start)
            strike_price = price_by_timestamp.get(interval_start)
            end_price = price_by_timestamp.get(interval_end)

            window_start_index = bisect.bisect_left(
                island_timestamps, previous_window_start
            )
            window_end_index = bisect.bisect_right(island_timestamps, interval_start)
            dqv_prices = island_prices[window_start_index:window_end_index]

            if (
                previous_start_price is not None
                and strike_price is not None
                and end_price is not None
                and previous_start_price > 0
                and strike_price > 0
                and len(dqv_prices) >= 2
            ):
                island_dataset_rows.append(
                    {
                        "start_timestamp": interval_start,
                        "end_timestamp": interval_end,
                        "strike_price": strike_price,
                        "end_price": end_price,
                        "prev_5min_log_return": calculate_log_return(
                            previous_start_price, strike_price
                        ),
                        "dqv": calculate_dqv(dqv_prices),
                        "resolution": 1 if strike_price < end_price else 0,
                    }
                )

            interval_start += step_ms

        island_dataset_rows = add_previous_10_session_returns(island_dataset_rows)
        dataset_rows.extend(island_dataset_rows)
        island_row_count = len(island_dataset_rows)

        island_summaries.append(
            (island_number, island_start, island_end, island_row_count)
        )

    dataset_dataframe = pd.DataFrame(dataset_rows, columns=OUTPUT_COLUMNS)
    return dataset_dataframe, island_summaries


def build_dataset_rows_stdlib(
    rows: list[tuple[int, float]],
    islands: list[tuple[int, int]],
    step_ms: int,
) -> tuple[list[dict[str, float | int]], list[tuple[int, int, int, int]]]:
    timestamps = [timestamp for timestamp, _ in rows]
    prices = [price for _, price in rows]
    price_by_timestamp = dict(zip(timestamps, prices))

    dataset_rows: list[dict[str, float | int]] = []
    island_summaries: list[tuple[int, int, int, int]] = []

    for island_number, (start_index, end_index) in enumerate(islands, start=1):
        island_timestamps = timestamps[start_index : end_index + 1]
        island_prices = prices[start_index : end_index + 1]
        island_start = island_timestamps[0]
        island_end = island_timestamps[-1]
        interval_start = ceil_to_boundary(island_start + FIVE_MINUTES_MS, step_ms)
        island_dataset_rows: list[dict[str, float | int]] = []

        while interval_start + FIVE_MINUTES_MS <= island_end:
            interval_end = interval_start + FIVE_MINUTES_MS
            previous_window_start = interval_start - FIVE_MINUTES_MS

            previous_start_price = price_by_timestamp.get(previous_window_start)
            strike_price = price_by_timestamp.get(interval_start)
            end_price = price_by_timestamp.get(interval_end)

            window_start_index = bisect.bisect_left(
                island_timestamps, previous_window_start
            )
            window_end_index = bisect.bisect_right(island_timestamps, interval_start)
            dqv_prices = island_prices[window_start_index:window_end_index]

            if (
                previous_start_price is not None
                and strike_price is not None
                and end_price is not None
                and previous_start_price > 0
                and strike_price > 0
                and len(dqv_prices) >= 2
            ):
                island_dataset_rows.append(
                    {
                        "start_timestamp": interval_start,
                        "end_timestamp": interval_end,
                        "strike_price": strike_price,
                        "end_price": end_price,
                        "prev_5min_log_return": calculate_log_return(
                            previous_start_price, strike_price
                        ),
                        "dqv": calculate_dqv(dqv_prices),
                        "resolution": 1 if strike_price < end_price else 0,
                    }
                )

            interval_start += step_ms

        island_dataset_rows = add_previous_10_session_returns(island_dataset_rows)
        dataset_rows.extend(island_dataset_rows)
        island_row_count = len(island_dataset_rows)

        island_summaries.append(
            (island_number, island_start, island_end, island_row_count)
        )

    return dataset_rows, island_summaries


def write_dataset(path: Path, dataframe: object) -> None:
    if pd is None:
        write_dataset_stdlib(path, dataframe)
        return
    dataframe.to_csv(path, index=False)


def write_dataset_stdlib(
    path: Path,
    rows: list[dict[str, float | int]],
) -> None:
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=OUTPUT_COLUMNS)
        writer.writeheader()
        writer.writerows(rows)


def main() -> None:
    args = parse_args()
    if args.step_seconds <= 0:
        raise ValueError("--step-seconds must be a positive integer")
    step_ms = args.step_seconds * 1000
    output = (args.output or default_output_path(args.input_csv)).resolve()

    cleaned_dataframe, dropped_duplicates = load_and_clean_rows(
        path=args.input_csv,
        timestamp_column=args.timestamp_column,
        price_column=args.price_column,
    )
    if pd is not None:
        is_empty = cleaned_dataframe.empty
        cleaned_row_count = len(cleaned_dataframe)
    else:
        is_empty = len(cleaned_dataframe) == 0
        cleaned_row_count = len(cleaned_dataframe)

    if is_empty:
        raise ValueError("No valid rows found in the input CSV")

    islands = find_islands(
        cleaned_dataframe,
        timestamp_column=args.timestamp_column,
        max_gap_ms=args.max_gap_ms,
    )
    dataset_dataframe, island_summaries = build_dataset_rows(
        cleaned_dataframe,
        islands,
        timestamp_column=args.timestamp_column,
        price_column=args.price_column,
        step_ms=step_ms,
    )
    write_dataset(output, dataset_dataframe)

    print(f"Output path: {output}")
    print(f"Read {cleaned_row_count} cleaned rows from {args.input_csv}")
    print(f"Dropped duplicate timestamps after sorting: {dropped_duplicates}")
    print(f"Using pandas: {'yes' if pd is not None else 'no'}")
    print("Window seconds: 300")
    print(f"Start timestamp step seconds: {args.step_seconds}")
    print(f"Detected {len(islands)} island(s)")
    for island_number, island_start, island_end, island_row_count in island_summaries:
        print(
            f"Island {island_number}: "
            f"start={island_start}, end={island_end}, "
            f"dataset_rows={island_row_count}"
        )
    print(f"Wrote {len(dataset_dataframe)} rows to {output}")


if __name__ == "__main__":
    main()
