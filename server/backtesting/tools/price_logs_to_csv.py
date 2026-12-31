#!/usr/bin/env python3
"""Convert market or crypto price-update JSONL logs to CSV."""

from __future__ import annotations

import argparse
import csv
import json
from pathlib import Path


MARKET_COLUMNS = (
    "asset_id",
    "event_type",
    "timestamp",
    "market",
    "best_bid",
    "best_ask",
    "spread",
)
CRYPTO_COLUMNS = ("symbol", "timestamp", "value")


def parse_entry(obj: object) -> tuple[str, dict] | None:
    """Return the log kind and normalized CSV row."""
    if not isinstance(obj, dict):
        return None
    if all(column in obj for column in CRYPTO_COLUMNS):
        return "crypto", {column: obj[column] for column in CRYPTO_COLUMNS}

    data = obj.get("data") if isinstance(obj.get("data"), dict) else obj
    if not isinstance(data, dict):
        return None
    if not any(key in data for key in ("asset_id", "event_type", "market", "best_bid", "best_ask")):
        return None
    return "market", {
        "asset_id": data.get("asset_id", obj.get("asset_id", "")),
        "event_type": data.get("event_type", ""),
        "timestamp": data.get("timestamp", ""),
        "market": data.get("market", obj.get("condition_id", "")),
        "best_bid": data.get("best_bid", ""),
        "best_ask": data.get("best_ask", ""),
        "spread": data.get("spread", ""),
    }


def read_rows(
    path: Path,
    *,
    kind: str,
    market: str | None,
    symbol: str | None,
) -> tuple[str, list[dict], int]:
    selected_kind = (
        kind
        if kind != "auto"
        else "crypto"
        if symbol
        else "market"
        if market
        else None
    )
    rows = []
    with path.open(encoding="utf-8") as source:
        for line in source:
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            parsed = parse_entry(obj)
            if parsed is None:
                continue
            row_kind, row = parsed
            if selected_kind is None:
                selected_kind = row_kind
            if row_kind != selected_kind:
                continue
            if market and row.get("market") != market:
                continue
            if symbol and str(row.get("symbol", "")).lower() != symbol:
                continue
            rows.append(row)

    if selected_kind is None:
        selected_kind = "crypto" if symbol else "market"

    dropped = 0
    if selected_kind == "crypto":
        rows.sort(key=lambda row: int(row["timestamp"]))
        deduplicated = []
        previous_timestamp = None
        for row in rows:
            timestamp = int(row["timestamp"])
            if timestamp == previous_timestamp:
                dropped += 1
                continue
            deduplicated.append(row)
            previous_timestamp = timestamp
        rows = deduplicated
    return selected_kind, rows, dropped


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "log_path",
        nargs="?",
        type=Path,
        default=Path(__file__).parent / "price_updates.log",
        help="Market or crypto JSONL log",
    )
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        default=Path(__file__).parent / "price_updates.csv",
        help="Output CSV path",
    )
    parser.add_argument("--kind", choices=("auto", "market", "crypto"), default="auto")
    filters = parser.add_mutually_exclusive_group()
    filters.add_argument("--market", help="Only include this market identifier")
    filters.add_argument("--symbol", help="Only include this crypto symbol")
    args = parser.parse_args()

    if args.market and args.kind == "crypto":
        parser.error("--market cannot be used with --kind crypto")
    if args.symbol and args.kind == "market":
        parser.error("--symbol cannot be used with --kind market")

    kind, rows, dropped = read_rows(
        args.log_path,
        kind=args.kind,
        market=args.market.strip() if args.market else None,
        symbol=args.symbol.strip().lower() if args.symbol else None,
    )
    columns = CRYPTO_COLUMNS if kind == "crypto" else MARKET_COLUMNS
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("w", newline="", encoding="utf-8") as output:
        writer = csv.DictWriter(output, fieldnames=columns)
        writer.writeheader()
        writer.writerows(rows)

    print(f"Wrote {len(rows)} {kind} rows to {args.output}")
    if kind == "crypto":
        print(f"Dropped duplicate timestamps after sorting: {dropped}")


if __name__ == "__main__":
    main()
