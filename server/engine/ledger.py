"""Ledger: a local fsync WAL first, then Postgres (engine_order, engine_fill, engine_settle; migration 055).

Each record is a full snapshot of one row (an order, a fill or a settlement) with a WAL sequence number `seq`. The
Postgres write is an upsert keyed by the row's primary key that keeps the row with the higher seq, so a record that
is written twice (a replay after a kill) gives the same table: no loss, no duplicate.

    ledger = Ledger(path, sink)
    ledger.recover()                  # after a start: re-queue every record after the ack, return all records
    ledger.record("order", key, row)  # write + fsync the WAL line; queue it for the sink
    ledger.flush()                    # write the queue to the sink, then fsync the ack (the last seq written)
    ledger.lag_s()                    # age of the oldest record not yet written to the sink (0 when none)

The risk gate refuses posts while lag_s() > MAX_LAG_S. A torn last WAL line (a kill in the middle of a write) is
skipped: its post never started, because the post comes only after record() returns.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterable, Protocol

log = logging.getLogger(__name__)

MAX_LAG_S = 5.0
KINDS = ("order", "fill", "settle")


class Sink(Protocol):
    def write(self, records: list[dict]) -> None: ...


class Wal:
    def __init__(self, path: str | os.PathLike):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.ack_path = self.path.with_name(self.path.name + ".ack")
        recs = self.read(self.path)
        # A new WAL file starts its seq at the clock in microseconds, so seq grows across WAL files too and the
        # "higher wal_seq wins" upsert stays right after a WAL file is rotated or lost.
        self.seq = max(recs[-1]["seq"] if recs else 0, self.read_ack(), int(time.time() * 1e6))
        self._repair_tail()
        self._fh = open(self.path, "ab")

    def _repair_tail(self) -> None:
        """Cut a torn last line, so the next record starts on a new line."""
        if not self.path.exists():
            return
        data = self.path.read_bytes()
        if data and not data.endswith(b"\n"):
            cut = data.rfind(b"\n") + 1
            with open(self.path, "r+b") as fh:
                fh.truncate(cut)
                fh.flush()
                os.fsync(fh.fileno())

    @staticmethod
    def read(path: str | os.PathLike) -> list[dict]:
        out: list[dict] = []
        try:
            with open(path, "rb") as fh:
                for line in fh:
                    if not line.endswith(b"\n"):
                        break                       # torn tail
                    try:
                        out.append(json.loads(line))
                    except ValueError:
                        break
        except FileNotFoundError:
            pass
        return out

    def append(self, rec: dict) -> dict:
        self.seq += 1
        rec = {**rec, "seq": self.seq}
        self._fh.write((json.dumps(rec, separators=(",", ":"), default=str) + "\n").encode())
        self._fh.flush()
        os.fsync(self._fh.fileno())
        return rec

    def read_ack(self) -> int:
        try:
            return int(self.ack_path.read_text().strip() or 0)
        except (OSError, ValueError):
            return 0

    def write_ack(self, seq: int) -> None:
        tmp = self.ack_path.with_name(self.ack_path.name + ".tmp")
        with open(tmp, "w") as fh:
            fh.write(str(seq))
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self.ack_path)

    def close(self) -> None:
        self._fh.close()


class Ledger:
    def __init__(self, path: str | os.PathLike, sink: Sink, clock: Callable[[], float] = time.time):
        self.wal = Wal(path)
        self.sink = sink
        self.clock = clock
        self.pending: list[dict] = []
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.write_errors = 0

    def recover(self) -> list[dict]:
        """All WAL records; the ones after the ack go back into the queue (their sink write may be lost)."""
        recs = Wal.read(self.wal.path)
        ack = self.wal.read_ack()
        with self._lock:
            have = {r["seq"] for r in self.pending}
            self.pending.extend(r for r in recs if r["seq"] > ack and r["seq"] not in have)
            self.pending.sort(key=lambda r: r["seq"])
        return recs

    def record(self, kind: str, key: Any, row: dict) -> dict:
        if kind not in KINDS:
            raise ValueError(f"unknown ledger kind {kind!r}")
        with self._lock:
            rec = self.wal.append({"kind": kind, "key": key, "t": self.clock(), "row": row})
            self.pending.append(rec)
        return rec

    def lag_s(self, now: float | None = None) -> float:
        with self._lock:
            if not self.pending:
                return 0.0
            first = self.pending[0]["t"]
        return max(0.0, (now if now is not None else self.clock()) - first)

    def flush(self, max_n: int = 500) -> int:
        """Write up to max_n queued records; returns the number written. A sink error keeps them queued."""
        with self._lock:
            batch = list(self.pending[:max_n])
        if not batch:
            return 0
        try:
            self.sink.write(batch)
        except Exception as e:
            self.write_errors += 1
            log.warning("ledger sink write failed: %s: %s", type(e).__name__, str(e)[:200])
            return 0
        last = batch[-1]["seq"]
        self.wal.write_ack(last)
        with self._lock:
            self.pending = [r for r in self.pending if r["seq"] > last]
        return len(batch)

    def start(self, interval_s: float = 0.2) -> None:
        def loop() -> None:
            while not self._stop.wait(interval_s):
                while self.flush():
                    pass
        self._thread = threading.Thread(target=loop, name="engine-ledger", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)
        self.flush()
        self.wal.close()


# ---- sinks ------------------------------------------------------------------------------------------------------------
PKS = {"order": ("order_key",), "fill": ("trade_id", "clob_order_id"), "settle": ("bot_id", "condition_id", "token_id")}
TABLES = {"order": "engine_order", "fill": "engine_fill", "settle": "engine_settle"}
COLUMNS = {
    "order": ("order_key", "bot_id", "stage_id", "mode", "condition_id", "token_id", "outcome", "side", "price",
              "size", "state", "clob_id", "size_matched", "reason", "created_t", "updated_t"),
    "fill": ("trade_id", "clob_order_id", "order_key", "bot_id", "mode", "condition_id", "token_id", "outcome",
             "side", "liquidity", "price", "size", "status", "final", "reversed", "tx_hash", "first_t", "updated_t"),
    "settle": ("bot_id", "condition_id", "token_id", "mode", "outcome", "shares", "cost", "payout", "pnl", "source",
               "settled_t"),
}


class MemorySink:
    """The upsert rule of PgSink on dicts (tests and dry runs)."""

    def __init__(self) -> None:
        self.tables: dict[str, dict[tuple, dict]] = {k: {} for k in KINDS}
        self.writes = 0
        self.fail = False

    def write(self, records: list[dict]) -> None:
        if self.fail:
            raise ConnectionError("sink down")
        for r in records:
            pk = tuple(r["row"][c] for c in PKS[r["kind"]])
            old = self.tables[r["kind"]].get(pk)
            if old is None or old["wal_seq"] < r["seq"]:
                self.tables[r["kind"]][pk] = {**r["row"], "wal_seq": r["seq"]}
        self.writes += 1


class PgSink:
    """Upserts into the engine_* tables. The row with the higher wal_seq wins, so a replay is idempotent. The seq is
    time based (see Wal), so it also grows across WAL files."""

    def __init__(self, connect: Callable[[], Any]):
        self.connect = connect
        self.conn = None

    def _sql(self, kind: str) -> str:
        cols = (*COLUMNS[kind], "wal_seq")
        pk = PKS[kind]
        upd = ", ".join(f"{c} = EXCLUDED.{c}" for c in cols if c not in pk)
        return (f"INSERT INTO {TABLES[kind]} ({', '.join(cols)}) VALUES ({', '.join(['%s'] * len(cols))}) "
                f"ON CONFLICT ({', '.join(pk)}) DO UPDATE SET {upd} WHERE {TABLES[kind]}.wal_seq < EXCLUDED.wal_seq")

    def write(self, records: list[dict]) -> None:
        if self.conn is None or getattr(self.conn, "closed", 0):
            self.conn = self.connect()
        try:
            with self.conn.cursor() as cur:
                for r in records:
                    row = r["row"]
                    cur.execute(self._sql(r["kind"]), (*(row.get(c) for c in COLUMNS[r["kind"]]), r["seq"]))
            self.conn.commit()
        except Exception:
            try:
                self.conn.rollback()
            except Exception:
                self.conn = None
            raise


def replay_into(records: Iterable[dict], sink: Sink) -> None:
    sink.write(list(records))
