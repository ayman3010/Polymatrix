#!/usr/bin/env python3
"""Download PMData Polymarket and Chainlink datasets without storing credentials."""

from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sys
import time
import urllib.error
import urllib.request
import zipfile


API_ROOT = "https://api.pmdata.dev"
DEFAULT_ROOT = Path("server/backtesting/data/pmdata")
COINS = ("btc", "eth", "sol", "xrp", "bnb", "hype", "doge", "zec")
TIMEFRAMES = ("5m", "15m", "1h", "4h")
DATA_TYPES = ("l2", "trades", "onchain_fills", "spot", "twap60")
CHAINLINK_TYPES = {
    "spot": ("streams", "spot", "official_chainlink_spot"),
    "twap60": ("streams_twap60s", "twap60", "official_chainlink_twap60"),
}
SLUG_RE = re.compile(r"^(?P<coin>[a-z0-9]+)-updown-(?P<timeframe>5m|15m|1h)-(?P<epoch>[0-9]+)$")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--coin", choices=COINS, help="Required for daily downloads")
    parser.add_argument("--start", type=dt.date.fromisoformat, help="First UTC day, YYYY-MM-DD")
    parser.add_argument("--end", type=dt.date.fromisoformat, help="Last UTC day, inclusive")
    parser.add_argument("--timeframe", choices=TIMEFRAMES, help="Required for daily downloads")
    parser.add_argument("--data-type", choices=DATA_TYPES, default="l2")
    parser.add_argument("--slug", help="Download only this market; coin/timeframe/dates are inferred")
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    parser.add_argument("--max-files", type=int, help="4h only: stop after this number of new downloads")
    parser.add_argument("--keep-archive", action="store_true", help="Keep the verified source ZIP after extraction")
    parser.add_argument(
        "--refresh",
        action="store_true",
        help="Download again even when a verified manifest already exists",
    )
    parser.add_argument("--min-free-gb", type=float, default=10.0)
    args = parser.parse_args()
    if args.slug and args.data_type in CHAINLINK_TYPES:
        parser.error("--slug applies to Polymarket data, not daily Chainlink data")
    if args.slug:
        match = SLUG_RE.fullmatch(args.slug)
        if not match:
            parser.error("slug must look like btc-updown-5m-1789084800")
        args.coin = match["coin"]
        args.timeframe = match["timeframe"]
        args.market_day = dt.datetime.fromtimestamp(int(match["epoch"]), dt.timezone.utc).date()
    elif not all((args.coin, args.start, args.end)):
        parser.error("daily mode requires --coin, --start, and --end")
    elif args.data_type not in CHAINLINK_TYPES and not args.timeframe:
        parser.error("Polymarket daily mode also requires --timeframe")
    elif args.max_files is not None and args.timeframe != "4h":
        parser.error("--max-files applies to --timeframe 4h")
    elif args.end < args.start:
        parser.error("--end must be on or after --start")
    return args


def atomic_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, indent=2, default=str) + "\n")
    temporary.replace(path)


def sha256(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def download(url: str, destination: Path, api_key: str, min_free_bytes: int) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    if shutil.disk_usage(destination.parent).free < min_free_bytes:
        raise RuntimeError(f"free disk space is below the reserve ({min_free_bytes:,} bytes)")
    partial = destination.with_suffix(destination.suffix + ".partial")
    for attempt in range(1, 4):
        try:
            request = urllib.request.Request(
                url,
                headers={"api_key": api_key, "User-Agent": "research-client/1.0"},
            )
            with urllib.request.urlopen(request, timeout=180) as response, partial.open("wb") as output:
                expected = response.headers.get("Content-Length")
                shutil.copyfileobj(response, output, length=1024 * 1024)
            if expected is not None and partial.stat().st_size != int(expected):
                raise IOError("downloaded Content-Length does not match response")
            partial.replace(destination)
            return
        except urllib.error.HTTPError as error:
            partial.unlink(missing_ok=True)
            if error.code in (401, 402, 403, 404, 429) or attempt == 3:
                raise
        except Exception:
            partial.unlink(missing_ok=True)
            if attempt == 3:
                raise
        time.sleep(attempt * 2)


HOURLY_NAMES = {"btc": "bitcoin", "eth": "ethereum", "sol": "solana", "xrp": "xrp", "bnb": "bnb", "hype": "hyperliquid", "doge": "dogecoin"}
HOURLY_RE = re.compile(r"^(?P<name>[a-z0-9]+)-up-or-down-(?P<month>[a-z]+)-(?P<day>[0-9]{1,2})-(?P<year>[0-9]{4})-(?P<hour>[0-9]{1,2})(?P<half>am|pm)-et$")
MONTHS = ("january", "february", "march", "april", "may", "june", "july", "august", "september", "october", "november", "december")


def market_start_utc(stem: str, coin: str, timeframe: str) -> dt.datetime | None:
    """Start of a market in UTC from its slug, or None if the slug does not belong to this coin and timeframe.

    5m and 15m slugs end in the start epoch (btc-updown-5m-1789084800). 1h slugs give the start hour in New York time
    (bitcoin-up-or-down-november-10-2026-10am-et)."""
    prefix = f"{coin}-updown-{timeframe}-"
    if stem.startswith(prefix):
        epoch = stem[len(prefix):]
        return dt.datetime.fromtimestamp(int(epoch), dt.timezone.utc) if epoch.isdigit() else None
    match = HOURLY_RE.fullmatch(stem)
    if timeframe != "1h" or not match or match["name"] != HOURLY_NAMES.get(coin) or match["month"] not in MONTHS:
        return None
    from zoneinfo import ZoneInfo

    hour = int(match["hour"]) % 12 + (12 if match["half"] == "pm" else 0)
    local = dt.datetime(int(match["year"]), MONTHS.index(match["month"]) + 1, int(match["day"]), hour,
                        tzinfo=ZoneInfo("America/New_York"))
    return local.astimezone(dt.timezone.utc)


def validate_archive(path: Path, coin: str, timeframe: str, day: dt.date) -> list[dict[str, object]]:
    members: list[dict[str, object]] = []
    with zipfile.ZipFile(path) as archive:
        files = [item for item in archive.infolist() if not item.is_dir()]
        if archive.testzip() is not None:
            raise ValueError("ZIP CRC validation failed")
        basenames = [Path(item.filename).name for item in files]
        if len(basenames) != len(set(basenames)):
            raise ValueError("archive has duplicate member basenames")
        for item, basename in zip(files, basenames):
            member = Path(item.filename)
            if member.is_absolute() or ".." in member.parts or not basename.endswith(".parquet"):
                raise ValueError(f"unsafe or unexpected archive member: {item.filename}")
            stem = Path(basename).stem
            start = market_start_utc(stem, coin, timeframe)
            if start is None:
                raise ValueError(f"unexpected market slug: {stem}")
            if start.date() != day:
                raise ValueError(f"member belongs to another UTC day: {stem}")
            members.append(
                {
                    "name": basename,
                    "compressed_bytes": item.compress_size,
                    "uncompressed_bytes": item.file_size,
                    "crc32": f"{item.CRC:08x}",
                }
            )
    return members


def extract_archive(path: Path, output: Path, members: list[dict[str, object]]) -> None:
    output.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path) as archive:
        by_name = {Path(item.filename).name: item for item in archive.infolist() if not item.is_dir()}
        for member in members:
            destination = output / str(member["name"])
            partial = destination.with_suffix(".parquet.partial")
            with archive.open(by_name[str(member["name"])]) as source, partial.open("wb") as target:
                shutil.copyfileobj(source, target, length=1024 * 1024)
            if partial.stat().st_size != member["uncompressed_bytes"]:
                raise IOError(f"extracted size mismatch for {member['name']}")
            partial.replace(destination)


def download_slug(args: argparse.Namespace, api_key: str) -> None:
    base = (
        args.root
        / "polymarket"
        / args.data_type
        / args.coin
        / args.timeframe
        / args.market_day.isoformat()
    )
    destination = base / f"{args.slug}.parquet"
    url = f"{API_ROOT}/download/{args.data_type}/{args.slug}.parquet"
    if not destination.exists():
        download(url, destination, api_key, int(args.min_free_gb * 1_000_000_000))
    if destination.stat().st_size < 4 or destination.read_bytes()[-4:] != b"PAR1":
        raise ValueError("download is not a readable Parquet container")
    atomic_json(
        destination.with_suffix(".manifest.json"),
        {
            "source": "PMData Polymarket UpDown market-slug API",
            "source_url": url,
            "retrieved_at": dt.datetime.now(dt.timezone.utc).isoformat(),
            "data_type": args.data_type,
            "coin": args.coin,
            "timeframe": args.timeframe,
            "market_slug": args.slug,
            "path": str(destination),
            "bytes": destination.stat().st_size,
            "sha256": sha256(destination),
        },
    )
    print(json.dumps({"status": "saved", "path": str(destination)}), flush=True)


def four_hour_starts(day: dt.date) -> list[dt.datetime]:
    """The 4h markets that start on this UTC day. They start at 0:00, 4:00, 8:00 ... New York time."""
    from zoneinfo import ZoneInfo

    starts = []
    for local_day in (day - dt.timedelta(days=1), day):
        for hour in range(0, 24, 4):
            local = dt.datetime(local_day.year, local_day.month, local_day.day, hour, tzinfo=ZoneInfo("America/New_York"))
            start = local.astimezone(dt.timezone.utc)
            if start.date() == day:
                starts.append(start)
    return starts


def download_four_hour_days(args: argparse.Namespace, api_key: str) -> int:
    """The 4h markets have no Day Bundle: one file for each market and UTC day, and one quota unit for each file.

    --start and --end are the UTC days on which the markets start. A market that is open at midnight UTC has two files."""
    new, day = 0, args.start
    while day <= args.end:
        for start in four_hour_starts(day):
            slug = f"{args.coin}-updown-4h-{int(start.timestamp())}"
            for part in sorted({start.date(), (start + dt.timedelta(hours=4, seconds=-1)).date()}):
                base = args.root / "polymarket" / args.data_type / args.coin / "4h" / part.isoformat()
                destination, manifest_path = base / f"{slug}.parquet", base / f"{slug}.manifest.json"
                url = f"{API_ROOT}/v1/polymarket/{args.data_type}/{part:%Y/%m/%d}/{slug}.parquet"
                if destination.exists() and manifest_path.exists() and not args.refresh:
                    if json.loads(manifest_path.read_text()).get("sha256") != sha256(destination):
                        raise ValueError(f"existing file does not match its manifest: {destination}")
                    print(json.dumps({"file": f"{part}/{slug}", "status": "reused"}), flush=True)
                    continue
                if args.max_files is not None and new >= args.max_files:
                    print(json.dumps({"state": "stopped at --max-files", "new_files": new}), flush=True)
                    return 0
                try:
                    download(url, destination, api_key, int(args.min_free_gb * 1_000_000_000))
                except urllib.error.HTTPError as error:
                    message = error.read(300).decode(errors="replace")
                    print(json.dumps({"file": f"{part}/{slug}", "status": "unavailable", "http_status": error.code, "message": message}), flush=True)
                    if error.code == 404:  # not recorded: it costs no quota
                        continue
                    return 3  # no access or no quota: more requests do not help
                new += 1
                atomic_json(
                    manifest_path,
                    {
                        "source": "PMData Polymarket V1 Parquet API",
                        "source_url": url,
                        "retrieved_at": dt.datetime.now(dt.timezone.utc).isoformat(),
                        "data_type": args.data_type,
                        "coin": args.coin,
                        "timeframe": "4h",
                        "market_slug": slug,
                        "utc_day_partition": part.isoformat(),
                        "bytes": destination.stat().st_size,
                        "sha256": sha256(destination),
                        **parquet_info(destination),
                    },
                )
                print(json.dumps({"file": f"{part}/{slug}", "status": "saved", "bytes": destination.stat().st_size}), flush=True)
        day += dt.timedelta(days=1)
    print(json.dumps({"state": "finished", "new_files": new}), flush=True)
    return 0


def parquet_info(path: Path) -> dict[str, object]:
    if path.stat().st_size < 8:
        raise ValueError("Parquet file is too small")
    with path.open("rb") as stream:
        if stream.read(4) != b"PAR1":
            raise ValueError("invalid Parquet header")
        stream.seek(-4, 2)
        if stream.read(4) != b"PAR1":
            raise ValueError("invalid Parquet footer")
    import duckdb

    connection = duckdb.connect(config={"memory_limit": "512MB", "threads": "1"})
    try:
        rows = connection.execute("select count(*) from read_parquet(?)", [str(path)]).fetchone()[0]
        schema = [
            {"name": row[0], "type": row[1]}
            for row in connection.execute(
                "describe select * from read_parquet(?)", [str(path)]
            ).fetchall()
        ]
    finally:
        connection.close()
    return {"rows": rows, "schema": schema}


def download_chainlink_days(args: argparse.Namespace, api_key: str) -> None:
    pair = f"{args.coin.upper()}USD"
    stream_name, directory_name, manifest_data_type = CHAINLINK_TYPES[args.data_type]
    run = args.root / "metadata" / "acquisitions" / (
        f"{args.coin}-{directory_name}_{args.start}_{args.end}"
    )
    run.mkdir(parents=True, exist_ok=True)
    lock_path = run / "download.lock"
    lock_stream = lock_path.open("a")
    fcntl.flock(lock_stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
    progress_path = run / "progress.json"
    progress = json.loads(progress_path.read_text()) if progress_path.exists() else {"jobs": {}}
    day = args.start
    while day <= args.end:
        progress["jobs"].setdefault(day.isoformat(), {"status": "pending"})
        day += dt.timedelta(days=1)
    progress.update(
        state="running",
        coin=args.coin,
        pair=pair,
        data_type=manifest_data_type,
        start=str(args.start),
        end_inclusive=str(args.end),
    )

    def persist() -> None:
        progress["updated_at"] = dt.datetime.now(dt.timezone.utc).isoformat()
        atomic_json(progress_path, progress)

    persist()
    try:
        for day_text in progress["jobs"]:
            day = dt.date.fromisoformat(day_text)
            destination = (
                args.root / "chainlink" / directory_name / pair / f"{day_text}.parquet"
            )
            manifest_path = destination.with_suffix(".manifest.json")
            url = (
                f"{API_ROOT}/v1/chainlink/{stream_name}/"
                f"{day:%Y/%m/%d}/{pair}.parquet"
            )
            try:
                status = "saved"
                if destination.exists() and manifest_path.exists() and not args.refresh:
                    old = json.loads(manifest_path.read_text())
                    if old.get("sha256") == sha256(destination):
                        status = "reused"
                    else:
                        raise ValueError("existing Chainlink file does not match its manifest")
                elif not destination.exists() or args.refresh:
                    download(url, destination, api_key, int(args.min_free_gb * 1_000_000_000))
                info = parquet_info(destination)
                manifest = {
                    "source": "PMData direct Chainlink day API",
                    "source_url": url,
                    "retrieved_at": dt.datetime.now(dt.timezone.utc).isoformat(),
                    "data_type": manifest_data_type,
                    "coin": args.coin,
                    "pair": pair,
                    "utc_day_partition": day_text,
                    "complete_utc_day": day < dt.datetime.now(dt.timezone.utc).date(),
                    "path": str(destination),
                    "bytes": destination.stat().st_size,
                    "sha256": sha256(destination),
                    **info,
                }
                atomic_json(manifest_path, manifest)
                progress["jobs"][day_text] = {
                    "status": status,
                    "manifest": str(manifest_path),
                    "bytes": manifest["bytes"],
                    "rows": manifest["rows"],
                }
            except urllib.error.HTTPError as error:
                progress["jobs"][day_text] = {"status": "unavailable", "http_status": error.code}
            except Exception as error:
                progress["jobs"][day_text] = {
                    "status": "failed",
                    "error": f"{type(error).__name__}: {error}",
                }
            persist()
            print(json.dumps({"day": day_text, **progress["jobs"][day_text]}), flush=True)
        progress["state"] = "finished"
    finally:
        persist()
        lock_stream.close()
        lock_path.unlink(missing_ok=True)


def download_days(args: argparse.Namespace, api_key: str) -> None:
    run = args.root / "metadata" / "acquisitions" / (
        f"{args.coin}-{args.timeframe}-{args.data_type}_{args.start}_{args.end}"
    )
    run.mkdir(parents=True, exist_ok=True)
    lock_path = run / "download.lock"
    lock_stream = lock_path.open("a")
    fcntl.flock(lock_stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
    progress_path = run / "progress.json"
    progress = json.loads(progress_path.read_text()) if progress_path.exists() else {"jobs": {}}
    day = args.start
    while day <= args.end:
        progress["jobs"].setdefault(day.isoformat(), {"status": "pending"})
        day += dt.timedelta(days=1)
    progress.update(
        state="running",
        coin=args.coin,
        timeframe=args.timeframe,
        data_type=args.data_type,
        start=str(args.start),
        end_inclusive=str(args.end),
        storage="extracted_parquet",
    )

    def persist() -> None:
        progress["updated_at"] = dt.datetime.now(dt.timezone.utc).isoformat()
        atomic_json(progress_path, progress)

    persist()
    try:
        for day_text, job in progress["jobs"].items():
            day = dt.date.fromisoformat(day_text)
            base = args.root / "polymarket" / args.data_type / args.coin / args.timeframe / day_text
            archive_path = run / "archives" / f"{day_text}.zip"
            manifest_path = base / "manifest.json"
            url = (
                f"{API_ROOT}/v1/polymarket/{args.data_type}/"
                f"{day:%Y/%m/%d}/{args.coin}-{args.timeframe}.zip"
            )
            try:
                verified_files = []
                if manifest_path.exists() and not args.refresh:
                    old = json.loads(manifest_path.read_text())
                    verified_files = old.get("files", [])
                    if verified_files and all(
                        (base / item["name"]).exists()
                        and sha256(base / item["name"]) == item["sha256"]
                        for item in verified_files
                    ):
                        status = "reused"
                    else:
                        verified_files = []
                if not verified_files:
                    if not archive_path.exists():
                        download(url, archive_path, api_key, int(args.min_free_gb * 1_000_000_000))
                    members = validate_archive(archive_path, args.coin, args.timeframe, day)
                    extract_archive(archive_path, base, members)
                    verified_files = [
                        {
                            "name": item["name"],
                            "bytes": (base / item["name"]).stat().st_size,
                            "sha256": sha256(base / item["name"]),
                            "source_crc32": item["crc32"],
                        }
                        for item in members
                    ]
                    archive_sha256 = sha256(archive_path)
                    archive_bytes = archive_path.stat().st_size
                    status = "saved"
                else:
                    archive_sha256 = old.get("source_archive_sha256")
                    archive_bytes = old.get("source_archive_bytes")
                manifest = {
                    "source": "PMData Polymarket UpDown day API",
                    "source_url": url,
                    "retrieved_at": dt.datetime.now(dt.timezone.utc).isoformat(),
                    "data_type": args.data_type,
                    "coin": args.coin,
                    "timeframe": args.timeframe,
                    "utc_day": day_text,
                    "complete_utc_day": day < dt.datetime.now(dt.timezone.utc).date(),
                    "source_archive_bytes": archive_bytes,
                    "source_archive_sha256": archive_sha256,
                    "storage": "extracted_parquet",
                    "file_count": len(verified_files),
                    "files": verified_files,
                }
                atomic_json(manifest_path, manifest)
                if archive_path.exists() and not args.keep_archive:
                    archive_path.unlink()
                progress["jobs"][day_text] = {
                    "status": status,
                    "manifest": str(manifest_path),
                    "files": len(verified_files),
                    "source_archive_bytes": archive_bytes,
                    "storage": "extracted_parquet",
                }
            except urllib.error.HTTPError as error:
                progress["jobs"][day_text] = {"status": "unavailable", "http_status": error.code}
            except Exception as error:
                progress["jobs"][day_text] = {
                    "status": "failed",
                    "error": f"{type(error).__name__}: {error}",
                }
            persist()
            print(json.dumps({"day": day_text, **progress["jobs"][day_text]}), flush=True)
        progress["state"] = "finished"
    finally:
        persist()
        lock_stream.close()
        lock_path.unlink(missing_ok=True)


def main() -> int:
    args = parse_args()
    api_key = os.environ.get("PMDATA_API_KEY")
    if not api_key:
        print("PMDATA_API_KEY is required and is never written to disk", file=sys.stderr)
        return 2
    args.root.mkdir(parents=True, exist_ok=True)
    if args.slug:
        download_slug(args, api_key)
    elif args.data_type in CHAINLINK_TYPES:
        download_chainlink_days(args, api_key)
    elif args.timeframe == "4h":
        return download_four_hour_days(args, api_key)
    else:
        download_days(args, api_key)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
