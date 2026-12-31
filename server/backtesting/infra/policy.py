"""Development access, chronological folds and append-only trial registration."""
from __future__ import annotations

from dataclasses import dataclass
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3

from .config import PRICE_HISTORY_US
from .types import Market, SECOND, utc_us, json_value

DEVELOPMENT_START = utc_us("2026-08-14T00:00:00Z")
DEVELOPMENT_END = utc_us("2026-09-13T00:00:00Z")
FINAL_START = utc_us("2026-09-14T00:00:00Z")
FINAL_END = utc_us("2026-10-12T00:00:00Z")


@dataclass(frozen=True)
class Fold:
    name: str
    train_start: int
    train_end: int
    validation_start: int
    validation_end: int

    def training_example(self, market: Market, target_end: int, label_available: int | None,
                         lookback_us: int = 0, target_horizon_us: int = 0) -> bool:
        cutoff = self.validation_start - max(3600 * SECOND, lookback_us, target_horizon_us)
        return (self.train_start <= market.start_us < market.end_us <= min(self.train_end, cutoff)
                and target_end <= cutoff and label_available is not None and label_available <= cutoff)

    def evaluation_market(self, market: Market) -> bool:
        return self.validation_start <= market.start_us < market.end_us <= self.validation_end


def folds():
    def day(s):
        return utc_us(f"2026-{s}T00:00:00Z")
    return tuple(Fold(name, DEVELOPMENT_START, day(a), day(a), day(b)) for name, a, b in (
        ("walk_forward_1", "08-24", "08-29"), ("walk_forward_2", "08-29", "09-03"),
        ("walk_forward_3", "09-03", "09-08"), ("confirmation", "09-08", "09-13")))


class DevelopmentPolicy:
    """No final-release override in this version. Guard BEFORE opening data files.

    This is an accidental-access guard for managed readers, not a Python/filesystem
    sandbox. Strategy plugins must not open raw data or legacy chart readers.
    """

    def __init__(self, start_us: int, end_us: int):
        if not DEVELOPMENT_START <= start_us < end_us <= DEVELOPMENT_END:
            raise PermissionError("Research reads are restricted to Aug 14–Sep 12 development data")
        self.start_us, self.end_us = start_us, end_us

    def market(self, market: Market):
        if not self.start_us <= market.start_us < market.end_us <= self.end_us:
            raise PermissionError(f"Market crosses the allowed interval: {market.slug}")

    def path(self, root: Path, path: Path):
        resolved = path.resolve()
        if not resolved.is_relative_to(root.resolve()):
            raise PermissionError("Input escapes its registered dataset root")
        # Paths are constructed from checked market/day identities, never broad globs.
        return resolved

    def price_observation(self, observation_us: int):
        return DEVELOPMENT_START - PRICE_HISTORY_US <= observation_us < self.end_us


class LocalDataPolicy(DevelopmentPolicy):
    """Read downloaded PMData without a research date-window restriction."""

    def __init__(self, start_us: int, end_us: int):
        if start_us >= end_us:
            raise ValueError("Local data interval must have a start before its end")
        self.start_us, self.end_us = start_us, end_us

    def price_observation(self, observation_us: int):
        return self.start_us - PRICE_HISTORY_US <= observation_us < self.end_us


class ResearchPolicy(DevelopmentPolicy):
    """User-authorized reporting through Sep 13 for every supported series."""
    def __init__(self, start_us, end_us):
        if not DEVELOPMENT_START <= start_us < end_us <= FINAL_START:
            raise PermissionError("Research reads end September 13; the final holdout is blocked")
        self.start_us, self.end_us = start_us, end_us

    def market(self, market):
        super().market(market)
        frame=(market.end_us-market.start_us)//(60*SECOND)
        if (market.asset,frame) not in {('btc',5),('eth',5),('sol',5),('btc',15)}:
            raise PermissionError("Unsupported research series")


def reporting_folds():
    return (*tuple(f for f in folds() if f.name != 'walk_forward_1'),
            Fold('september13', DEVELOPMENT_START, DEVELOPMENT_END, DEVELOPMENT_END, FINAL_START))


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=json_value,
                                     separators=(",", ":"), allow_nan=False).encode()).hexdigest()


class September13BTCPolicy(DevelopmentPolicy):
    """User-authorized September 13 BTC 5m experiment; no final-test release."""

    def __init__(self, start_us: int, end_us: int):
        if not DEVELOPMENT_END <= start_us < end_us <= FINAL_START:
            raise PermissionError("This authorization covers September 13 only")
        self.start_us, self.end_us = start_us, end_us

    def market(self, market: Market):
        super().market(market)
        if market.asset != "btc" or market.end_us - market.start_us != 300 * SECOND:
            raise PermissionError("September 13 authorization covers BTC 5m only")


class Registry:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS trials (digest TEXT PRIMARY KEY, specification TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS runs (id INTEGER PRIMARY KEY, digest TEXT, status TEXT, detail TEXT)")

    def register(self, specification: dict) -> str:
        required = {"hypothesis", "mechanism", "features", "universe", "decision_times", "execution_style",
                    "parameters", "max_lookback_us", "risk_budget", "primary_metric", "falsification"}
        if required - specification.keys():
            raise ValueError(f"Incomplete preregistration: {sorted(required - specification.keys())}")
        digest = fingerprint(specification)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute("SELECT 1 FROM trials WHERE digest=?", (digest,)).fetchone():
                if db.execute("SELECT COUNT(*) FROM trials").fetchone()[0] >= 50:
                    raise ValueError("First-cycle 50-configuration limit reached")
                db.execute("INSERT INTO trials VALUES (?,?)", (digest, json.dumps(specification, default=json_value, sort_keys=True)))
        return digest

    def record(self, digest, status, detail):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("INSERT INTO runs(digest,status,detail) VALUES (?,?,?)", (digest, status, detail))
