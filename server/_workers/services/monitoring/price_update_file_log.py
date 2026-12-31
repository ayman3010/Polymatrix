"""Append-only CSV price-update log with optional JSONL legacy and retention pruning."""

from __future__ import annotations

import csv
import io
import json
import logging
import os
import tempfile
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)

CSV_COLUMNS = (
    "logged_at",
    "asset_id",
    "event_type",
    "timestamp",
    "market",
    "best_bid",
    "best_ask",
    "spread",
)


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def event_time_from_row(row: Dict[str, Any]) -> Optional[datetime]:
    """Event time for retention: prefers logged_at, then timestamp (ms/seconds/ISO)."""
    raw_logged = row.get("_logged_at") or row.get("logged_at")
    if isinstance(raw_logged, str):
        try:
            return _as_utc(datetime.fromisoformat(raw_logged.replace("Z", "+00:00")))
        except ValueError:
            pass

    ts = row.get("timestamp")
    if ts is None:
        return None
    if isinstance(ts, (int, float)):
        t = float(ts)
        if t >= 1e12:
            t /= 1000.0
        return datetime.fromtimestamp(t, tz=timezone.utc)
    if isinstance(ts, str):
        try:
            return _as_utc(datetime.fromisoformat(ts.replace("Z", "+00:00")))
        except ValueError:
            pass
        try:
            t = float(ts)
            if t >= 1e12:
                t /= 1000.0
            return datetime.fromtimestamp(t, tz=timezone.utc)
        except ValueError:
            pass
    return None


def format_csv_row(price_data: Dict[str, Any]) -> str:
    """One CSV data row (no header), with logged_at filled in."""
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="")
    row_out: List[Any] = []
    for name in CSV_COLUMNS:
        if name == "logged_at":
            row_out.append(datetime.now(timezone.utc).isoformat())
        else:
            v = price_data.get(name)
            row_out.append("" if v is None else v)
    w.writerow(row_out)
    return buf.getvalue().rstrip("\r\n")


def csv_header_line() -> str:
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="")
    w.writerow(CSV_COLUMNS)
    return buf.getvalue().rstrip("\r\n")


def csv_line_to_dict(line: str) -> Dict[str, Any]:
    cells = next(csv.reader([line]))
    return {CSV_COLUMNS[i]: cells[i] if i < len(cells) else "" for i in range(len(CSV_COLUMNS))}


def _filter_lines_by_age(
    stripped_lines: List[str], cutoff: datetime
) -> Tuple[List[str], bool]:
    """Return kept lines and whether any data row was dropped."""
    if not stripped_lines:
        return [], False

    dropped_any = False
    kept: List[str] = []

    if stripped_lines[0].lstrip().startswith("{"):
        for line in stripped_lines:
            if not line.strip():
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                kept.append(line)
                continue
            et = event_time_from_row(obj)
            if et is None or et >= cutoff:
                kept.append(line)
            else:
                dropped_any = True
        return kept, dropped_any

    kept.append(stripped_lines[0])
    for line in stripped_lines[1:]:
        if not line.strip():
            continue
        et = event_time_from_row(csv_line_to_dict(line))
        if et is None or et >= cutoff:
            kept.append(line)
        else:
            dropped_any = True
    return kept, dropped_any


def _atomic_rewrite(path: str, lines: List[str]) -> None:
    dir_name = os.path.dirname(path) or "."
    os.makedirs(dir_name, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".price_updates_", suffix=".csv.tmp", dir=dir_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            for line in lines:
                out.write(line)
                out.write("\n")
        os.replace(tmp_path, path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


class PriceUpdateFileLog:
    """Writes `path` as CSV; rewrites occasionally to enforce a rolling retention window."""

    def __init__(
        self,
        path: str,
        *,
        retention: timedelta,
        prune_interval_s: float = 3600.0,
    ) -> None:
        self.path = path
        self.retention = retention
        self.prune_interval_s = prune_interval_s
        self._last_prune_at = 0.0
        self._logged_warning = False

    def warn_once(self, msg: str) -> None:
        if self._logged_warning:
            return
        self._logged_warning = True
        logger.warning(msg)

    def _rotate_legacy_jsonl_if_needed(self) -> None:
        if not os.path.isfile(self.path) or os.path.getsize(self.path) == 0:
            return
        with open(self.path, "r", encoding="utf-8") as f:
            first = f.readline()
        if not first.lstrip().startswith("{"):
            return
        base, ext = os.path.splitext(self.path)
        legacy = f"{base}.legacy.jsonl" if ext else f"{self.path}.legacy.jsonl"
        if os.path.exists(legacy):
            legacy = (
                f"{base}.legacy.{int(time.time())}.jsonl"
                if ext
                else f"{self.path}.legacy.{int(time.time())}.jsonl"
            )
        try:
            os.replace(self.path, legacy)
            logger.info(
                "Renamed legacy JSONL price log to %s; new CSV writes go to %s",
                legacy,
                self.path,
            )
        except OSError as e:
            self.warn_once(f"Could not rotate legacy JSONL price log at {self.path}: {e}")

    def prune_to_retention(self) -> None:
        """Remove rows older than ``retention`` (no-op if nothing to drop)."""
        if not self.path or not os.path.isfile(self.path):
            return

        cutoff = datetime.now(timezone.utc) - self.retention
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                stripped = [ln.rstrip("\r\n") for ln in f.readlines()]
        except OSError as e:
            self.warn_once(f"Could not read price log for pruning at {self.path}: {e}")
            return

        kept, dropped_any = _filter_lines_by_age(stripped, cutoff)
        if not dropped_any:
            return

        try:
            _atomic_rewrite(self.path, kept)
        except Exception as e:
            self.warn_once(f"Failed to prune price log at {self.path}: {e}")

    def append_lines(self, lines: Sequence[str]) -> None:
        """Append CSV data rows; write header when the file is new; prune on interval."""
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        self._rotate_legacy_jsonl_if_needed()

        empty = not os.path.isfile(self.path) or os.path.getsize(self.path) == 0
        with open(self.path, "a", encoding="utf-8", newline="") as f:
            if empty:
                f.write(csv_header_line() + "\n")
            for line in lines:
                f.write(line + "\n")


    def touch_prune_clock(self) -> None:
        """Call after an out-of-band prune (e.g. on worker start) so the interval resets."""
        self._last_prune_at = time.monotonic()
