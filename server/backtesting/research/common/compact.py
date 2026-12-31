"""Loader of the nightly compact tables (schema: README.md in the compact folder; builder: compact-data/build_compact.py).

    from common import compact as C          # with server/backtesting/research on sys.path
    C.days("tob", "btc_5m")                    # the open days of a table
    C.load("bbo100", "btc_5m", "2026-11-01", "2026-11-07")
    C.load("cex", "binance-perp_BTCUSDT", "2026-11-01", "2026-11-07")
    C.load("chainlink", None, "2026-11-01", "2026-11-07")
    C.markets("btc_5m")
    C.games("2026-11-01", "2026-11-07")       # (markets, fills) of the closed game markets

Sealed holdout (rule 8.15): the newest SEAL_DAYS UTC days (today and the SEAL_DAYS days before it) are sealed. A read
that touches a sealed day raises SealedError, unless the call gives `frozen_rule=<commit sha of the frozen rule>`;
each such read is logged in <compact>/_sealed_access.jsonl. Screens and studies call without `frozen_rule`.
Days are UTC days of the recorder files; `end` is inclusive.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
from pathlib import Path

import pandas as pd

ROOT = Path(os.environ.get("COMPACT_DIR", "./data/research/compact"))
SEAL_DAYS = int(os.environ.get("COMPACT_SEAL_DAYS", "7"))
KEYED = {"tob", "bbo100", "prints", "snap", "newlevel", "cex", "binance"}   # one file per key (series or venue_SYM)
PLAIN = {"chainlink", "gaps"}
GAMES = {"games_markets": "markets", "games_fills": "fills"}
_DAY = re.compile(r"(\d{4}-\d{2}-\d{2})\.parquet$")
_SHA = re.compile(r"^[0-9a-f]{7,40}$")


class SealedError(PermissionError):
    pass


def seal_start(today: dt.date | None = None) -> str:
    """The first sealed UTC day."""
    today = today or dt.datetime.now(dt.timezone.utc).date()
    return (today - dt.timedelta(days=SEAL_DAYS)).isoformat()


def _folder(table: str, root: Path) -> tuple[Path, str]:
    if table in GAMES:
        return root / "games", GAMES[table] + "_"
    if table in KEYED or table in PLAIN:
        return root, table + "_"
    raise ValueError(f"unknown table {table!r}")


def _files(table: str, key: str | None, root: Path) -> dict[str, Path]:
    folder, prefix = _folder(table, root)
    if table in KEYED:
        if not key:
            raise ValueError(f"table {table!r} needs a key (series such as btc_5m, or venue_SYMBOL for cex)")
        prefix += key + "_"
    out = {}
    for p in folder.glob(prefix + "*.parquet"):
        m = _DAY.search(p.name)
        if m and p.name == f"{prefix}{m.group(1)}.parquet":
            out[m.group(1)] = p
    return dict(sorted(out.items()))


def _check(days: list[str], frozen_rule: str | None, what: str, root: Path, today: dt.date | None) -> None:
    first = seal_start(today)
    sealed = [d for d in days if d >= first]
    if not sealed:
        return
    if frozen_rule is None:
        raise SealedError(f"{what}: days {sealed[0]}..{sealed[-1]} are sealed (rule 8.15, seal starts {first}). "
                          "Read them only for a frozen rule: frozen_rule=<commit sha>.")
    if not _SHA.match(frozen_rule):
        raise ValueError("frozen_rule must be the commit sha of the frozen rule")
    with open(root / "_sealed_access.jsonl", "a") as f:
        f.write(json.dumps({"time": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), "rule": frozen_rule,
                            "what": what, "days": sealed}) + "\n")


def days(table: str, key: str | None = None, *, sealed: bool = False, root: Path | None = None,
         today: dt.date | None = None) -> list[str]:
    """The days on disk of a table. sealed=False (default) leaves out the sealed days."""
    out = list(_files(table, key, root or ROOT))
    return out if sealed else [d for d in out if d < seal_start(today)]


def load(table: str, key: str | None = None, start: str | None = None, end: str | None = None, *,
         frozen_rule: str | None = None, columns: list[str] | None = None, root: Path | None = None,
         today: dt.date | None = None) -> pd.DataFrame:
    """Concat the day files of a table from start to end (inclusive). No start or end: every open day."""
    root = root or ROOT
    files = _files(table, key, root)
    if start is None and end is None and frozen_rule is None:
        pick = [d for d in files if d < seal_start(today)]
    else:
        pick = [d for d in files if (start is None or d >= start) and (end is None or d <= end)]
    _check(pick, frozen_rule, f"{table}/{key}", root, today)
    if not pick:
        return pd.DataFrame(columns=columns) if columns else pd.DataFrame()
    parts = [pd.read_parquet(files[d], columns=columns) for d in pick]
    df = pd.concat(parts, ignore_index=True)
    if "slug" in df and str(df.slug.dtype) != "category":
        df["slug"] = df.slug.astype("category")
    return df


def markets(series: str | None = None, *, frozen_rule: str | None = None, root: Path | None = None,
            today: dt.date | None = None) -> pd.DataFrame:
    """markets.parquet; markets that start on a sealed day are left out unless frozen_rule is given."""
    root = root or ROOT
    m = pd.read_parquet(root / "markets.parquet")
    if series:
        m = m[m.series == series]
    day = pd.to_datetime(m.start, unit="s", utc=True).dt.strftime("%Y-%m-%d")
    if frozen_rule is None:
        return m[day < seal_start(today)].reset_index(drop=True)
    _check(sorted(set(day)), frozen_rule, f"markets/{series}", root, today)
    return m.reset_index(drop=True)


def games(start: str | None = None, end: str | None = None, *, frozen_rule: str | None = None,
          root: Path | None = None, today: dt.date | None = None) -> tuple[pd.DataFrame, pd.DataFrame]:
    """(markets, fills) of the closed game markets that ended from start to end (UTC days of the market end)."""
    kw = dict(frozen_rule=frozen_rule, root=root, today=today)
    return load("games_markets", None, start, end, **kw), load("games_fills", None, start, end, **kw)


def status(root: Path | None = None) -> dict:
    """The last nightly run: <compact>/_status.json."""
    p = (root or ROOT) / "_status.json"
    return json.loads(p.read_text()) if p.exists() else {}
