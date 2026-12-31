#!/usr/bin/env python3
"""Convert every pulled day of our box data to the PMData format, where PMData has no data for that day.

- Book and trades of every recorded series (btc/eth/sol/xrp, 5m/15m): scripts/recorder_to_pmdata.py, for each
  day folder on the SanDisk and each series that PMData lacks on that day. A series day built from the same
  recorder files that are there now is skipped, so a normal night stays fast.
- Chainlink spot and TWAP 60 s: scripts/rtds_to_pmdata_chainlink.py, for each day of a rotated RTDS log and for
  today (from the copy of the box's live log), where PMData lacks the day. A converted day is skipped the same way.
The charts and backtests read these files where PMData has none. scripts/pull_chainlink_rtds.py runs this at the
end of the nightly pull, so a Mac that was off for some nights catches up on the next run.

    python3 scripts/convert_recent_days.py
"""

import argparse
import json
import re
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import recorder_to_pmdata  # noqa: E402
import rtds_to_pmdata_chainlink  # noqa: E402

PMDATA = recorder_to_pmdata.REPO_ROOT / "server" / "backtesting" / "data" / "pmdata"


_CLOB_FILE = re.compile(r"^clob_(btc|eth|sol|xrp)_(5|15)m_\d{8}T\d{2}_")


def recorded_series(day: date) -> list[tuple[str, int]]:
    """(coin, minutes) of every recorder book series with a file in the day folder or the next one."""
    found = set()
    for d in (day, day + timedelta(days=1)):
        for f in (recorder_to_pmdata.RAW_ROOT / d.isoformat()).glob("clob_*.jsonl.gz"):
            m = _CLOB_FILE.match(f.name)
            if m:
                found.add((m[1], int(m[2])))
    return sorted(found)


def pmdata_has_day(day: date, coin: str = "btc", tf: int = 5) -> bool:
    manifest = PMDATA / "polymarket" / "l2" / coin / f"{tf}m" / day.isoformat() / "manifest.json"
    try:
        return bool(json.loads(manifest.read_text()).get("complete_utc_day"))
    except (OSError, ValueError):
        return False


def book_up_to_date(day: date, coin: str = "btc", tf: int = 5) -> bool:
    """True when the converted series day was built from the same recorder files that are on the SanDisk now."""
    out = recorder_to_pmdata.OUT_ROOT / "polymarket" / "l2" / coin / f"{tf}m" / day.isoformat() / "manifest.json"
    try:
        done = set(json.loads(out.read_text()).get("source_files") or [])
    except (OSError, ValueError):
        return False
    raw = recorder_to_pmdata.RAW_ROOT
    start = datetime(day.year, day.month, day.day, tzinfo=timezone.utc)
    hours = [start + timedelta(hours=k) for k in range(-1, 26)]
    now = {str(Path(f).relative_to(raw)) for f in recorder_to_pmdata.hour_files(raw, f"clob_{coin}_{tf}m", hours)}
    return now <= done


def chainlink_up_to_date(day: date) -> bool:
    """True when every Chainlink file of the day was built from the rotated logs that exist now (today is redone)."""
    raw = rtds_to_pmdata_chainlink.RAW_ROOT
    names = {f"crypto_price_updates.log-{(day + timedelta(days=k)).strftime('%Y%m%d')}.gz" for k in (0, 1, 2)}
    names = {n for n in names if (raw / n).exists()}
    out = rtds_to_pmdata_chainlink.OUT_ROOT / "chainlink"
    for feed in ("spot", "twap60"):
        manifest = out / feed / "BTCUSD" / f"{day}.manifest.json"
        try:
            if not names <= set(json.loads(manifest.read_text()).get("source_files") or []):
                return False
        except (OSError, ValueError):
            return False
    return True


def pulled_days() -> list[date]:
    """UTC days with recorder book files or a rotated RTDS log on the SanDisk, plus today."""
    days = {datetime.now(timezone.utc).date()}
    for folder in recorder_to_pmdata.RAW_ROOT.glob("20??-??-??"):
        try:
            days.add(date.fromisoformat(folder.name))
        except ValueError:
            pass
    for log in rtds_to_pmdata_chainlink.RAW_ROOT.glob("crypto_price_updates.log-*.gz"):
        try:
            days.add(datetime.strptime(log.name[-11:-3], "%Y%m%d").date() - timedelta(days=1))
        except ValueError:
            pass
    return sorted(days)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.parse_args(argv)
    today = datetime.now(timezone.utc).date()
    for day in pulled_days():
        for coin, tf in recorded_series(day):
            if pmdata_has_day(day, coin, tf):
                continue  # PMData has the book; recorder conversion not needed
            if not book_up_to_date(day, coin, tf):
                # force: a day converted before more hours were pulled is built again from all its files
                recorder_to_pmdata.convert_day(day, recorder_to_pmdata.RAW_ROOT, recorder_to_pmdata.OUT_ROOT,
                                               coin, tf, force=True)
        if (PMDATA / "chainlink" / "spot" / "BTCUSD" / f"{day}.parquet").exists():
            continue
        if day == today or not chainlink_up_to_date(day):
            rtds_to_pmdata_chainlink.convert_day(day, rtds_to_pmdata_chainlink.RAW_ROOT,
                                                 rtds_to_pmdata_chainlink.OUT_ROOT, force=day != today)
    return 0


if __name__ == "__main__":
    sys.exit(main())
