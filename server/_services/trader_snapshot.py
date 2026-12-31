"""Persistent, atomic PnL snapshots with bounded background refreshes.

Set TRADER_CACHE_PATH to a persistent local volume when running in a container.
SQLite leases deduplicate refreshes across application processes on that volume.
"""
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from typing import Any
import json
import logging
import os
from pathlib import Path
import sqlite3
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

logger = logging.getLogger(__name__)
_POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix="trader-sync")
_SLOTS = threading.BoundedSemaphore(2)
FRESH_SECONDS = 300
FULL_SYNC_SECONDS = 86400
# Progress renews the lease every page, so a stalled sync frees the wallet soon.
LEASE_SECONDS = 120


def _open_with_retry(path, attempts=6):
    """The cache can sit on an external drive that briefly refuses opens
    ("unable to open database file"); one such blip failed a 90k-row sync."""
    for attempt in range(attempts):
        try:
            db = sqlite3.connect(path, timeout=30)
            db.execute("SELECT 1")
            return db
        except sqlite3.OperationalError as error:
            if "unable to open" not in str(error) or attempt + 1 == attempts:
                raise
            logger.warning("Trader cache open failed (%s); retrying", error)
            time.sleep(0.5 * 2 ** attempt)


def _pid_alive(pid) -> bool:
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _closed_index_row(wallet, position):
    return (
        wallet,
        str(position["conditionId"]).lower() + ":" + str(position.get("asset") or position["outcomeIndex"]),
        str(position.get("title", "")),
        float(position.get("realizedPnl", 0) or 0),
        normalize_timestamp_ms(position.get("timestamp")),
        json.dumps(position, separators=(",", ":")),
    )


def normalize_timestamp_ms(value: Any) -> int:
    if value is None:
        return 0

    if isinstance(value, (int, float)):
        if value <= 0:
            return 0
        return int(value if value > 1_000_000_000_000 else value * 1000)

    try:
        numeric = float(value)
        if numeric > 0:
            return int(numeric if numeric > 1_000_000_000_000 else numeric * 1000)
    except (TypeError, ValueError):
        pass

    if isinstance(value, str):
        for fmt in ("%Y-%m-%d", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S"):
            try:
                parsed = datetime.strptime(value, fmt).replace(tzinfo=timezone.utc)
                return int(parsed.timestamp() * 1000)
            except ValueError:
                continue
        try:
            # Polymarket commonly returns ISO-8601 timestamps with a
            # fractional part and/or a trailing Z.
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return int(parsed.timestamp() * 1000)
        except ValueError:
            pass

    return 0


class TraderSnapshotStore:
    def __init__(self, path=None):
        self.path = str(path or os.getenv("TRADER_CACHE_PATH") or
                        Path(__file__).resolve().parents[1] / "var" / "trader-cache.sqlite3")
        self._init_lock = threading.Lock()
        self._initialized = False

    @contextmanager
    def connect(self):
        if not self._initialized:
            with self._init_lock:
                if not self._initialized:
                    Path(self.path).parent.mkdir(parents=True, exist_ok=True)
                    with closing(_open_with_retry(self.path)) as db:
                        db.execute("PRAGMA journal_mode=WAL")
                        db.execute("""CREATE TABLE IF NOT EXISTS snapshots (
                            wallet TEXT PRIMARY KEY, payload TEXT NOT NULL,
                            updated REAL NOT NULL, full_sync REAL NOT NULL)""")
                        db.execute("""CREATE TABLE IF NOT EXISTS refreshes (
                            wallet TEXT PRIMARY KEY, token TEXT, lease REAL NOT NULL,
                            progress INTEGER NOT NULL DEFAULT 0, error TEXT, pid INTEGER)""")
                        for column in ("pid INTEGER", "partial TEXT"):
                            try:
                                db.execute(f"ALTER TABLE refreshes ADD COLUMN {column}")
                            except sqlite3.OperationalError:
                                pass
                        db.execute("""CREATE TABLE IF NOT EXISTS closed_positions (
                            wallet TEXT NOT NULL, identity TEXT NOT NULL, title TEXT NOT NULL,
                            pnl REAL NOT NULL, ts INTEGER NOT NULL, payload TEXT NOT NULL,
                            PRIMARY KEY (wallet, identity))""")
                        db.execute("CREATE INDEX IF NOT EXISTS closed_by_date ON closed_positions(wallet, ts, identity)")
                        db.execute("CREATE INDEX IF NOT EXISTS closed_by_pnl ON closed_positions(wallet, pnl, identity)")
                        db.commit()
                    self._initialized = True
        db = _open_with_retry(self.path)
        # WAL + NORMAL skips an fsync per commit. A cold sync commits several
        # times per page, and on the external drive those fsyncs halved paging.
        db.execute("PRAGMA synchronous=NORMAL")
        try:
            with db:
                yield db
        finally:
            db.close()

    def read(self, wallet):
        with self.connect() as db:
            row = db.execute("SELECT payload, updated, full_sync FROM snapshots WHERE wallet=?", (wallet,)).fetchone()
        return {"data": json.loads(row[0]), "updatedAt": row[1], "fullSyncAt": row[2]} if row else None

    def read_partial(self, wallet):
        """Provisional stats a cold sync published so far, or None."""
        with self.connect() as db:
            row = db.execute("SELECT partial FROM refreshes WHERE wallet=?", (wallet,)).fetchone()
        return json.loads(row[0]) if row and row[0] else None

    def all_closed(self, wallet):
        """Decode compact closed-position rows for incremental sync and exports."""
        with self.connect() as db:
            rows = db.execute(
                "SELECT payload FROM closed_positions WHERE wallet=?", (wallet,)
            ).fetchall()
        return [json.loads(row[0]) for row in rows]

    def resume_offset(self, wallet):
        with self.connect() as db:
            row = db.execute("SELECT progress FROM refreshes WHERE wallet=?", (wallet,)).fetchone()
            snapshot = db.execute("SELECT 1 FROM snapshots WHERE wallet=?", (wallet,)).fetchone()
        if snapshot or not row:
            return 0
        return int(row[0] or 0)

    def upsert_closed(self, wallet, positions):
        if not positions:
            return
        indexed = [_closed_index_row(wallet, position) for position in positions]
        with self.connect() as db:
            db.executemany("INSERT OR REPLACE INTO closed_positions VALUES (?, ?, ?, ?, ?, ?)", indexed)

    def closed_page(self, wallet, offset, limit, search, pnl, sort, direction):
        # Filter, sort and paginate in storage; avoid decoding all history for
        # every page. Column and direction are selected from a fixed allowlist.
        where, args = "wallet=?", [wallet]
        if search:
            needle = search.lower()
            where += """ AND (
                instr(lower(title), ?) > 0
                OR instr(lower(coalesce(json_extract(payload, '$.slug'), '')), ?) > 0
                OR instr(lower(coalesce(json_extract(payload, '$.eventSlug'), '')), ?) > 0
                OR instr(replace(lower(coalesce(json_extract(payload, '$.slug'), '')), '-', ' '), ?) > 0
                OR instr(replace(lower(coalesce(json_extract(payload, '$.eventSlug'), '')), '-', ' '), ?) > 0
            )"""
            args.extend([needle, needle, needle, needle, needle])
        if pnl != "all":
            where += " AND pnl " + ("> 0" if pnl == "positive" else "< 0")
        order = "ASC" if direction == "asc" else "DESC"
        # Allowlisted ORDER BY only: never interpolate the raw sort param.
        slug_expr = (
            "lower(coalesce(nullif(json_extract(payload, '$.slug'), ''), "
            "nullif(json_extract(payload, '$.eventSlug'), ''), title))"
        )
        outcome_expr = "lower(coalesce(json_extract(payload, '$.outcome'), ''))"
        if sort == "slug":
            order_sql = f"{slug_expr} {order}, {outcome_expr} {order}, identity {order}"
        elif sort == "date":
            order_sql = f"ts {order}, {slug_expr} ASC, identity {order}"
        else:
            order_sql = f"pnl {order}, {slug_expr} ASC, identity {order}"
        with self.connect() as db:
            db.execute("BEGIN")
            if not db.execute("SELECT 1 FROM snapshots WHERE wallet=?", (wallet,)).fetchone():
                return None
            total = db.execute(f"SELECT count(*) FROM closed_positions WHERE {where}", args).fetchone()[0]
            rows = db.execute(
                f"SELECT payload FROM closed_positions WHERE {where} ORDER BY {order_sql} LIMIT ? OFFSET ?",
                [*args, limit, offset],
            ).fetchall()
        return {"rows": [json.loads(row[0]) for row in rows], "total": total,
                "hasMore": offset + limit < total}

    def search_markets(self, wallet, query, limit=500, offset=0, *, slug_like=None):
        """Distinct closed markets matching title/slug like the positions table.

        ``slug_like`` is a list of SQL LIKE patterns; a row must match one of
        them. The replay search passes the crypto minute-market patterns so
        the group-by does not scan every other market the wallet traded.
        """
        # ``limit=None`` returns every matching market in one query. Paging
        # with OFFSET re-runs the whole group-by per page, which costs about
        # a second a page on a wallet with 30k markets.
        if limit is not None:
            limit = max(1, min(int(limit or 500), 500))
        offset = max(0, int(offset or 0))
        needle = (query or "").strip().lower()
        where = "wallet=?"
        args: list[Any] = [wallet]
        slug = "lower(coalesce(json_extract(payload, '$.slug'), ''))"
        if slug_like:
            where += " AND (" + " OR ".join(f"{slug} LIKE ?" for _ in slug_like) + ")"
            args.extend(slug_like)
        event = "lower(coalesce(json_extract(payload, '$.eventSlug'), ''))"
        spaced_slug = f"replace({slug}, '-', ' ')"
        spaced_event = f"replace({event}, '-', ' ')"
        if needle:
            where += f""" AND (
                instr(lower(title), ?) > 0
                OR instr({slug}, ?) > 0
                OR instr({event}, ?) > 0
                OR instr({spaced_slug}, ?) > 0
                OR instr({spaced_event}, ?) > 0
            )"""
            args.extend([needle, needle, needle, needle, needle])
        with self.connect() as db:
            rows = db.execute(
                f"""SELECT
                        coalesce(nullif(json_extract(payload, '$.slug'), ''), '') AS slug,
                        min(title) AS title,
                        min(json_extract(payload, '$.conditionId')) AS condition_id,
                        min(json_extract(payload, '$.eventSlug')) AS event_slug,
                        sum(pnl) AS pnl,
                        max(ts) AS ts
                    FROM closed_positions
                    WHERE {where}
                    GROUP BY 1
                    HAVING slug != ''
                    ORDER BY ts DESC
                    LIMIT ? OFFSET ?""",
                [*args, -1 if limit is None else limit, offset],
            ).fetchall()
        return [
            {
                "slug": row[0],
                "title": row[1],
                "conditionId": row[2],
                "eventSlug": row[3],
                "pnl": row[4],
                "closedAt": row[5],
            }
            for row in rows
        ]

    def activity_histogram(self, wallet):
        """Daily closed-position counts for the activity chart. None until synced."""
        with self.connect() as db:
            if not db.execute("SELECT 1 FROM snapshots WHERE wallet=?", (wallet,)).fetchone():
                return None
            rows = db.execute(
                """SELECT (ts / 86400000) * 86400000 AS day,
                          count(*) AS positions,
                          count(DISTINCT json_extract(payload, '$.conditionId')) AS markets,
                          coalesce(sum(CAST(json_extract(payload, '$.totalBought') AS REAL)), 0) AS volume,
                          coalesce(sum(pnl), 0) AS pnl
                   FROM closed_positions
                   WHERE wallet=? AND ts > 0
                   GROUP BY 1
                   ORDER BY 1""",
                (wallet,),
            ).fetchall()
        return [
            {
                "t": int(row[0]),
                "positions": int(row[1]),
                "markets": int(row[2] or 0),
                "volume": float(row[3] or 0),
                "pnl": float(row[4] or 0),
            }
            for row in rows
        ]

    def activity_weekday_hours(self, wallet):
        """Sparse UTC weekday/hour counts. Empty list until synced."""
        with self.connect() as db:
            if not db.execute("SELECT 1 FROM snapshots WHERE wallet=?", (wallet,)).fetchone():
                return None
            rows = db.execute(
                """SELECT CAST(strftime('%w', ts / 1000, 'unixepoch') AS INTEGER) AS dow,
                          CAST(strftime('%H', ts / 1000, 'unixepoch') AS INTEGER) AS hour,
                          count(*) AS positions
                   FROM closed_positions
                   WHERE wallet=? AND ts > 0
                   GROUP BY 1, 2""",
                (wallet,),
            ).fetchall()
        return [
            {"dow": int(row[0]), "hour": int(row[1]), "positions": int(row[2])}
            for row in rows
        ]

    def positions_for_slug(self, wallet, slug):
        with self.connect() as db:
            rows = db.execute(
                """SELECT payload, pnl FROM closed_positions
                   WHERE wallet=? AND json_extract(payload, '$.slug') = ?""",
                (wallet, slug),
            ).fetchall()
        return [{"payload": json.loads(row[0]), "pnl": row[1]} for row in rows]

    def status(self, wallet):
        with self.connect() as db:
            row = db.execute(
                "SELECT lease, progress, error, token, pid FROM refreshes WHERE wallet=?", (wallet,)
            ).fetchone()
            snapshot = db.execute("SELECT updated FROM snapshots WHERE wallet=?", (wallet,)).fetchone()
        live = bool(row and row[0] > time.time() and row[3] and _pid_alive(row[4]))
        return {
            "updatedAt": snapshot[0] if snapshot else None,
            "refreshing": live,
            "recordsProcessed": row[1] if row else 0,
            "error": row[2] if row else None,
        }

    def start(self, wallet, loader):
        """Schedule once; never queue unbounded work or block a request on history."""
        if not _SLOTS.acquire(blocking=False):
            return
        token = uuid.uuid4().hex
        try:
            with self.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                now = time.time()
                snapshot = db.execute("SELECT updated FROM snapshots WHERE wallet=?", (wallet,)).fetchone()
                job = db.execute(
                    "SELECT lease, token, progress, pid FROM refreshes WHERE wallet=?", (wallet,)
                ).fetchone()
                live = bool(job and job[0] > now and job[1] and _pid_alive(job[3]))
                if (snapshot and now - snapshot[0] < FRESH_SECONDS) or live:
                    _SLOTS.release()
                    return
                progress_start = int(job[2] or 0) if job and not snapshot else 0
                db.execute(
                    "INSERT OR REPLACE INTO refreshes (wallet, token, lease, progress, error, pid) VALUES (?, ?, ?, ?, NULL, ?)",
                    (wallet, token, now + LEASE_SECONDS, progress_start, os.getpid()),
                )
            _POOL.submit(self._run, wallet, token, loader)
        except Exception:
            _SLOTS.release()
            raise

    def _run(self, wallet, token, loader):
        started = time.monotonic()
        try:
            def progress(count):
                with self.connect() as db:
                    updated = db.execute("UPDATE refreshes SET progress=?, lease=? WHERE wallet=? AND token=?",
                                         (count, time.time() + LEASE_SECONDS, wallet, token))
                    if not updated.rowcount:
                        raise RuntimeError("Refresh lease superseded")

            def publish(stats):
                encoded = json.dumps(stats, separators=(",", ":"))
                with self.connect() as db:
                    db.execute("UPDATE refreshes SET partial=? WHERE wallet=? AND token=?",
                               (encoded, wallet, token))

            old = self.read(wallet)
            full = old is None
            data = loader(old["data"] if old else None, full, progress, publish)
            # Stats stay in the snapshot blob. Closed history lives only in the
            # indexed table so a 10k+ wallet does not json-load megabytes on
            # every /stats poll.
            encoded = json.dumps({"stats": data["stats"]}, separators=(",", ":"))
            indexed = [_closed_index_row(wallet, position) for position in data["closed"]]
            with self.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                job = db.execute("SELECT token FROM refreshes WHERE wallet=?", (wallet,)).fetchone()
                if not job or job[0] != token:
                    return
                now = time.time()
                db.execute("DELETE FROM closed_positions WHERE wallet=?", (wallet,))
                db.executemany("INSERT INTO closed_positions VALUES (?, ?, ?, ?, ?, ?)", indexed)
                db.execute("INSERT OR REPLACE INTO snapshots VALUES (?, ?, ?, ?)",
                           (wallet, encoded, now, now if full else old["fullSyncAt"]))
                db.execute("UPDATE refreshes SET token=NULL, lease=0, error=NULL, partial=NULL WHERE wallet=?", (wallet,))
            logger.info("Trader sync completed wallet=%s records=%s elapsed=%.2fs full=%s",
                        wallet, len(data["closed"]), time.monotonic() - started, full)
        except Exception:
            logger.exception("Trader history refresh failed for %s", wallet)
            with self.connect() as db:
                db.execute("UPDATE refreshes SET token=NULL, lease=?, error=? WHERE wallet=? AND token=?",
                           (time.time() + 30, "History refresh failed. Retrying shortly.", wallet, token))
        finally:
            _SLOTS.release()


snapshot_store = TraderSnapshotStore()
