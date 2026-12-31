#!/usr/bin/env python3
"""Fetch missing complete UTC days for the project's canonical PMData datasets."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
DATA_ROOT = REPO_ROOT / "server" / "backtesting" / "data" / "pmdata"
FETCHER = REPO_ROOT / "scripts" / "fetch_pmdata.py"
FIRST_DAY = date(2026, 8, 14)


@dataclass(frozen=True)
class Dataset:
    coin: str
    data_type: str
    timeframe: str | None = None

    @property
    def name(self) -> str:
        middle = f"-{self.timeframe}" if self.timeframe else ""
        return f"{self.coin}{middle}-{self.data_type}"

    def manifest(self, day: date, root: Path = DATA_ROOT) -> Path:
        if self.data_type in {"spot", "twap60"}:
            pair = f"{self.coin.upper()}USD"
            return (
                root
                / "chainlink"
                / self.data_type
                / pair
                / f"{day.isoformat()}.manifest.json"
            )
        return (
            root
            / "polymarket"
            / self.data_type
            / self.coin
            / str(self.timeframe)
            / day.isoformat()
            / "manifest.json"
        )


DATASETS = tuple(
    Dataset(coin, data_type, timeframe)
    for data_type in ("l2", "trades")
    for coin, timeframe in (("btc", "5m"), ("eth", "5m"), ("sol", "5m"), ("btc", "15m"))
) + tuple(
    Dataset(coin, data_type)
    for data_type in ("spot", "twap60")
    for coin in ("btc", "eth", "sol")
)


def manifest_is_complete(dataset: Dataset, day: date, root: Path = DATA_ROOT) -> bool:
    manifest_path = dataset.manifest(day, root)
    if not manifest_path.is_file():
        return False
    try:
        manifest = json.loads(manifest_path.read_text())
    except (OSError, json.JSONDecodeError):
        return False
    if manifest.get("complete_utc_day") is False:
        return False
    if dataset.data_type in {"spot", "twap60"}:
        data_path = manifest_path.with_suffix("").with_suffix(".parquet")
        return (
            data_path.is_file()
            and manifest.get("bytes") == data_path.stat().st_size
            and manifest.get("rows", 0) > 0
        )
    files = manifest.get("files")
    if not isinstance(files, list) or manifest.get("file_count") != len(files):
        return False
    base = manifest_path.parent
    return bool(files) and all(
        (base / item.get("name", "")).is_file()
        and (base / item["name"]).stat().st_size == item.get("bytes")
        for item in files
    )


def missing_ranges(
    dataset: Dataset, start: date, end: date, root: Path = DATA_ROOT
) -> list[tuple[date, date]]:
    missing = []
    day = start
    while day <= end:
        if not manifest_is_complete(dataset, day, root):
            missing.append(day)
        day += timedelta(days=1)
    ranges: list[tuple[date, date]] = []
    for day in missing:
        if not ranges or day != ranges[-1][1] + timedelta(days=1):
            ranges.append((day, day))
        else:
            ranges[-1] = (ranges[-1][0], day)
    return ranges


def load_repo_env() -> None:
    path = REPO_ROOT / ".env"
    if not path.is_file():
        return
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if not key or key in os.environ:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        os.environ[key] = value


def fetch(dataset: Dataset, start: date, end: date, python: Path) -> int:
    command = [
        str(python),
        str(FETCHER),
        "--coin",
        dataset.coin,
        "--start",
        start.isoformat(),
        "--end",
        end.isoformat(),
        "--data-type",
        dataset.data_type,
    ]
    if dataset.timeframe:
        command.extend(("--timeframe", dataset.timeframe))
    print(f"fetching {dataset.name}: {start} through {end}", flush=True)
    return subprocess.run(command, cwd=REPO_ROOT, check=False).returncode


def main() -> int:
    if len(sys.argv) != 1:
        print("This command takes no arguments.", file=sys.stderr)
        return 2
    load_repo_env()
    if not os.environ.get("PMDATA_API_KEY"):
        print(
            "PMDATA_API_KEY is missing from the environment and repo .env.",
            file=sys.stderr,
        )
        return 2
    target = datetime.now(timezone.utc).date() - timedelta(days=1)
    if target < FIRST_DAY:
        print("No completed UTC day is in the configured range.")
        return 0
    python = REPO_ROOT / ".venv" / "bin" / "python"
    if not python.is_file():
        python = Path(sys.executable)

    planned = [
        (dataset, start, end)
        for dataset in DATASETS
        for start, end in missing_ranges(dataset, FIRST_DAY, target)
    ]
    if not planned:
        print(f"PMData is current through {target} UTC; nothing downloaded.")

    failures = 0
    for dataset, start, end in planned:
        if fetch(dataset, start, end, python):
            failures += 1
            continue
        remaining = missing_ranges(dataset, start, end)
        if remaining:
            failures += 1
            print(
                f"{dataset.name} remains incomplete: "
                + ", ".join(f"{lo}..{hi}" for lo, hi in remaining),
                file=sys.stderr,
            )
    # Retry pending outcomes even when all downloads were already complete.
    print("Checking settlement labels.", flush=True)
    labels = subprocess.run([str(python), str(REPO_ROOT / 'scripts/sync_pmdata_resolutions.py'),
                             '--root', str(DATA_ROOT), '--start', FIRST_DAY.isoformat(),
                             '--end', target.isoformat()], cwd=REPO_ROOT, check=False)
    if labels.returncode:
        failures += 1
    if failures:
        print(f"Sync finished with {failures} failed download/label-recovery task(s).", file=sys.stderr)
        return 1
    print(f"PMData sync complete through {target} UTC.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
