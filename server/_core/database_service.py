"""Database service for managing PostgreSQL connections."""

import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, Dict, Optional

import psycopg2
import psycopg2.extras
import psycopg2.pool
from dotenv import load_dotenv

logger = logging.getLogger(__name__)


class _KeepOpenPool(psycopg2.pool.ThreadedConnectionPool):
    """A thread pool that keeps every returned connection open, up to maxconn.

    psycopg2 keeps a returned connection only while fewer than minconn are idle and closes the others. When
    several order claims run at once (one per bot on a Binance move), the extra ones then open a new connection
    each (about 14 ms of SCRAM auth on the box, more when several run on 2 CPUs) and close it again: claims took
    55 to 140 ms in such events against 5 ms alone (box sampler, Oct 24)."""

    def _connect(self, key=None):
        conn = super()._connect(key)
        # Open time of a connection not taken yet: a new connection needs no SELECT 1 check.
        self.__dict__.setdefault("born", {})[id(conn)] = time.monotonic()
        return conn

    def _putconn(self, conn, key=None, close=False):
        minconn = self.minconn
        self.minconn = self.maxconn         # putconn holds the pool lock, so no other call sees this
        try:
            super()._putconn(conn, key, close)
        finally:
            self.minconn = minconn


class _AutocommitPool(_KeepOpenPool):
    """A pool of autocommit connections: one statement is one round trip (no BEGIN, no COMMIT)."""

    def _connect(self, key=None):
        conn = super()._connect(key)
        conn.autocommit = True
        return conn


class _Lane:
    """One pool and its free slots. get_connection waits for a slot (up to the wait time), so a burst waits for a
    connection and does not fail at once with PoolError. Each connection taken holds one slot until it is
    returned or discarded."""

    def __init__(self, name: str, pool, size: int):
        self.name = name
        self.pool = pool
        self.size = size
        self.slots = threading.BoundedSemaphore(size)


class DatabaseService:
    """Singleton service for managing pooled PostgreSQL connections."""

    _instance = None
    _lock = threading.Lock()
    _initialized = False
    _connection_pool = None

    _POOL_MIN_CONN = 2
    # 17 threads can hold a connection at the same time (live 2, paper 8, default 6, lab strike 1). Each process
    # can open 20 + the live lane; Postgres allows 100 by default (max_connections).
    _POOL_MAX_CONN = 20
    # Only the live order path uses this lane (execute_query(..., lane="live")): paper bursts cannot take its
    # connections. Its connections are autocommit, so the one-statement claim is one round trip.
    _LIVE_LANE = "live"
    _LIVE_POOL_CONN = 2
    # A query waits this long for a free connection, then raises PoolError.
    _POOL_WAIT_SEC = 2.0
    # A connection idle longer than this gets a SELECT 1 before its query; others go straight to the query
    # (a dead one fails with OperationalError, is discarded, and the query runs again on a new connection).
    # The live lane never pings: live orders come minutes apart, so nearly every claim would pay a second round
    # trip before the post. A dead live connection takes the same discard and query again.
    _PING_IDLE_SEC = 30.0
    _PG_PORT_DEFAULT = "5432"
    _CONNECT_TIMEOUT_SEC = 5
    _GET_CONNECTION_RETRIES = 3
    _QUERY_RETRIES = 3
    # Keepalive so server doesn't close idle connections (e.g. overnight workers).
    _KEEPALIVES_IDLE = 60
    _VALID_STATUSES = (
        psycopg2.extensions.STATUS_READY,
        psycopg2.extensions.STATUS_BEGIN,
    )

    def __new__(cls):
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = super().__new__(cls)
                    cls._instance._initialized = False
                    cls._instance._connection_pool = None
                    cls._instance._lanes = {}
                    cls._instance._conn_lock = threading.Lock()
                    cls._instance._taken = {}         # id(conn) -> its lane, while the connection is out
                    cls._instance._idle_since = {}    # id(conn) -> monotonic time it was returned
        return cls._instance

    def _initialize(self):
        """Load environment config and initialize the connection pool once."""
        if self._initialized:
            return

        self._load_database_env()
        self._create_connection_pool()
        self._initialized = True

    def _load_database_env(self):
        """Load environment variables from `.dbenv` first, then fallback to `.env`."""
        project_root = Path(__file__).resolve().parents[2]
        for env_file in (".dbenv", ".env"):
            env_path = project_root / env_file
            if env_path.exists():
                load_dotenv(dotenv_path=env_path)
                return

    def _build_pool_config(self) -> Dict[str, Any]:
        """Build DB pool configuration from environment variables."""
        database_url = os.getenv("DATABASE_URL")
        keepalive = {
            "keepalives": 1,
            "keepalives_idle": self._KEEPALIVES_IDLE,
            "keepalives_interval": 10,
            "keepalives_count": 5,
            "connect_timeout": self._CONNECT_TIMEOUT_SEC,
        }
        if database_url:
            out = {"dsn": database_url, **keepalive}
            return out

        db_config = {
            "host": os.getenv("PGHOST"),
            "port": os.getenv("PGPORT", self._PG_PORT_DEFAULT),
            "database": os.getenv("PGDATABASE"),
            "user": os.getenv("PGUSER"),
            "password": os.getenv("PGPASSWORD"),
            **keepalive,
        }

        if not all(db_config.get(k) for k in ("host", "port", "database", "user", "password")):
            raise ValueError(
                "Missing database credentials. Set DATABASE_URL or individual "
                "PGHOST, PGPORT, PGDATABASE, PGUSER, PGPASSWORD"
            )
        return db_config

    def _create_connection_pool(self):
        """Create and validate the shared pool and the live lane."""
        try:
            db_config = self._build_pool_config()
            self._connection_pool = _KeepOpenPool(
                minconn=self._POOL_MIN_CONN,
                maxconn=self._POOL_MAX_CONN,
                **db_config,
            )

            # Validate pool immediately.
            test_conn = self._connection_pool.getconn()
            self._connection_pool.putconn(test_conn)
            self._lanes = {"default": _Lane("default", self._connection_pool, self._POOL_MAX_CONN)}
            logger.info(f"Database connection pool created successfully (min={self._POOL_MIN_CONN}, max={self._POOL_MAX_CONN})")
        except Exception as exc:
            raise RuntimeError(f"Failed to create database connection pool: {exc}")

        try:
            # Both live connections open now, so the first live claim does not pay for the connect.
            live_pool = _AutocommitPool(
                minconn=self._LIVE_POOL_CONN,
                maxconn=self._LIVE_POOL_CONN,
                **db_config,
            )
            self._lanes[self._LIVE_LANE] = _Lane(self._LIVE_LANE, live_pool, self._LIVE_POOL_CONN)
        except Exception as exc:
            # The live path then shares the default pool: slower and not reserved, but it still works.
            logger.error(f"Live database lane not created, the live path uses the shared pool: {exc}")

    def _is_connection_valid(self, conn) -> bool:
        """Return True when a connection object looks usable (status only)."""
        if not conn or conn.closed:
            return False
        try:
            return conn.status in self._VALID_STATUSES
        except (psycopg2.OperationalError, psycopg2.InterfaceError, AttributeError):
            return False
        except Exception:
            return True

    def _ping_connection(self, conn) -> bool:
        """Run a lightweight query to ensure the connection is really alive (e.g. not closed by server)."""
        if not conn or conn.closed:
            return False
        cursor = None
        try:
            cursor = conn.cursor()
            cursor.execute("SELECT 1")
            cursor.fetchone()
            return True
        except (psycopg2.OperationalError, psycopg2.InterfaceError):
            return False
        finally:
            self._close_cursor_safely(cursor)

    def _rollback_connection(self, conn, *, log_errors: bool) -> bool:
        """Attempt rollback and return True when rollback failed."""
        if not conn:
            return False
        try:
            if not conn.closed:
                conn.rollback()
            return False
        except Exception as exc:
            if log_errors:
                logger.warning(f"Failed to rollback connection: {exc}")
            return True

    @staticmethod
    def _close_cursor_safely(cursor):
        if cursor:
            try:
                cursor.close()
            except Exception:
                pass

    def _discard_connection_safely(self, conn):
        if conn:
            try:
                self.discard_connection(conn)
            except Exception:
                pass

    def _finalize_connection(self, conn, *, connection_was_bad: bool):
        """Return a healthy connection to the pool, otherwise discard it."""
        if not conn:
            return

        if connection_was_bad:
            self._discard_connection_safely(conn)
            return

        try:
            if not conn.closed:
                self.put_connection(conn)
            else:
                logger.debug("Discarding closed connection instead of returning to pool")
        except Exception as exc:
            logger.warning(f"Failed to return connection to pool: {exc}")
            self._discard_connection_safely(conn)

    def _lane(self, lane: Optional[str]) -> _Lane:
        if not self._initialized:
            self._initialize()
        if not self._connection_pool or "default" not in self._lanes:
            raise RuntimeError("Connection pool not initialized")
        return self._lanes.get(lane or "default") or self._lanes["default"]

    def _take(self, lane: _Lane):
        """A connection of the lane: wait for a free slot, then take one from the pool."""
        if not lane.slots.acquire(timeout=self._POOL_WAIT_SEC):
            raise psycopg2.pool.PoolError(
                f"connection pool exhausted: no free {lane.name} connection after {self._POOL_WAIT_SEC:.0f} s"
            )
        try:
            conn = lane.pool.getconn()
        except BaseException:
            lane.slots.release()
            raise
        with self._conn_lock:
            self._taken[id(conn)] = lane
            idle_since = self._idle_since.pop(id(conn), None)
            born = getattr(lane.pool, "born", {}).pop(id(conn), None)
            if idle_since is None:
                idle_since = born
        conn_needs_ping = lane.name != self._LIVE_LANE and (
            idle_since is None or time.monotonic() - idle_since > self._PING_IDLE_SEC)
        return conn, conn_needs_ping

    def _give_back(self, conn, *, close: bool) -> None:
        """Return (or with close, discard) a connection to the pool of its lane and free its slot."""
        with self._conn_lock:
            lane = self._taken.pop(id(conn), None)
            if close:
                self._idle_since.pop(id(conn), None)
        pool = lane.pool if lane else self._connection_pool
        try:
            if pool:
                pool.putconn(conn, close=close)
                if not close and not conn.closed:
                    with self._conn_lock:
                        self._idle_since[id(conn)] = time.monotonic()
        finally:
            if lane:
                lane.slots.release()

    def get_connection(self, lane: Optional[str] = None):
        """
        Get a database connection from the pool of the lane (default: the shared pool).

        Waits up to _POOL_WAIT_SEC for a free connection. Only a connection idle longer than
        _PING_IDLE_SEC gets a SELECT 1 check (never one of the live lane).

        Returns:
            psycopg2 connection object

        Raises:
            ValueError: If database credentials are missing
            psycopg2.pool.PoolError: If no connection is free after the wait
            psycopg2.Error: If connection fails
        """
        pool_lane = self._lane(lane)

        conn = None
        for attempt in range(self._GET_CONNECTION_RETRIES):
            conn, conn_needs_ping = self._take(pool_lane)
            if self._is_connection_valid(conn) and (not conn_needs_ping or self._ping_connection(conn)):
                return conn

            self._discard_connection_safely(conn)
            conn = None
            if attempt < self._GET_CONNECTION_RETRIES - 1:
                logger.warning(
                    "Got invalid or stale connection from pool, retrying "
                    f"({attempt + 1}/{self._GET_CONNECTION_RETRIES})"
                )

        raise RuntimeError("Could not obtain a valid database connection after retries")

    def put_connection(self, conn):
        """
        Return a connection to the pool.

        Args:
            conn: psycopg2 connection object to return to pool
        """
        if conn:
            try:
                self._give_back(conn, close=False)
            except Exception as exc:
                logger.error(f"Error returning connection to pool: {exc}")

    def discard_connection(self, conn):
        """
        Remove a bad connection from the pool and close it safely.

        Args:
            conn: psycopg2 connection object to discard
        """
        if conn:
            try:
                self._give_back(conn, close=True)
            except Exception:
                # Best effort fallback when pool bookkeeping fails.
                try:
                    conn.close()
                except Exception:
                    pass

    def execute_query(
        self,
        query: str,
        params: Optional[tuple] = None,
        fetch_one: bool = False,
        fetch_all: bool = False,
        lane: Optional[str] = None,
    ):
        """
        Execute a query and return results.

        Args:
            query: SQL query string
            params: Optional tuple of parameters for parameterized query
            fetch_one: If True, return single row (default: False)
            fetch_all: If True, return all rows (default: False)
            lane: "live" for the live order path only: its own 2 autocommit connections, so each statement
                is one atomic round trip. Use it only for single statements. Default: the shared pool.

        Returns:
            Query results (dict if fetch_one, list of dicts if fetch_all, None otherwise)
        """
        last_exception = None

        for attempt in range(self._QUERY_RETRIES):
            conn = None
            cursor = None
            connection_was_bad = False

            try:
                conn = self.get_connection(lane)

                if not self._is_connection_valid(conn):
                    connection_was_bad = True
                    raise psycopg2.OperationalError("Connection is not valid")

                cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
                if params:
                    cursor.execute(query, params)
                else:
                    cursor.execute(query)

                conn.commit()

                if fetch_one:
                    result = cursor.fetchone()
                    return dict(result) if result else None
                if fetch_all:
                    results = cursor.fetchall()
                    return [dict(row) for row in results]
                return None

            except (psycopg2.OperationalError, psycopg2.InterfaceError) as exc:
                last_exception = exc
                connection_was_bad = True

                if conn:
                    self._rollback_connection(conn, log_errors=False)
                    self._discard_connection_safely(conn)
                    conn = None

                self._close_cursor_safely(cursor)
                cursor = None

                if attempt < self._QUERY_RETRIES - 1:
                    logger.warning(
                        f"Database connection error (attempt {attempt + 1}/{self._QUERY_RETRIES}): "
                        f"{exc}. Retrying..."
                    )
                    continue

                logger.error(
                    f"Database connection error after {self._QUERY_RETRIES} attempts: {exc}"
                )
                raise

            except Exception as exc:
                last_exception = exc

                if conn and self._rollback_connection(conn, log_errors=True):
                    connection_was_bad = True
                    self._discard_connection_safely(conn)
                    conn = None

                raise

            finally:
                self._close_cursor_safely(cursor)
                self._finalize_connection(conn, connection_was_bad=connection_was_bad)

        if last_exception:
            raise last_exception
        raise RuntimeError("Failed to execute query after retries")

    def reset_pool(self):
        """
        Close all connections in the pool and reinitialize it.
        Useful for clearing stuck connections or resetting after errors.
        """
        for lane in list(self._lanes.values()):
            try:
                lane.pool.closeall()
                logger.info(f"Closed all connections in the {lane.name} pool")
            except Exception as exc:
                logger.warning(f"Error closing pool: {exc}")

        self._initialized = False
        self._connection_pool = None
        self._lanes = {}
        with self._conn_lock:
            self._idle_since.clear()

        self._initialize()
        logger.info("Connection pool reset and reinitialized")

    def get_pool_status(self):
        """
        Get status information about the connection pool.

        Returns:
            Dictionary with pool status information
        """
        if not self._connection_pool:
            return {"status": "not_initialized"}

        try:
            live = self._lanes.get(self._LIVE_LANE)
            return {
                "status": "initialized",
                "minconn": self._connection_pool.minconn,
                "maxconn": self._connection_pool.maxconn,
                "live_conn": live.size if live else 0,
            }
        except Exception as exc:
            return {"status": "error", "error": str(exc)}


# Singleton instance
database_service = DatabaseService()
