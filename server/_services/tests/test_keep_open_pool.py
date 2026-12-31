"""The database pool keeps returned connections open, so a burst of order claims opens no new connection."""
import os
import sys
from types import SimpleNamespace

import psycopg2.extensions as ext
import psycopg2.pool

SERVER_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if SERVER_DIR not in sys.path:
    sys.path.insert(0, SERVER_DIR)

from _core.database_service import _KeepOpenPool  # noqa: E402


class _Conn:
    def __init__(self, opened):
        opened.append(self)
        self.closed = False
        self.info = SimpleNamespace(transaction_status=ext.TRANSACTION_STATUS_IDLE)

    def close(self):
        self.closed = True


def _burst(pool, n):
    conns = [pool.getconn() for _ in range(n)]
    for conn in conns:
        pool.putconn(conn)


def test_a_burst_of_six_reuses_its_connections(monkeypatch):
    opened = []
    monkeypatch.setattr(psycopg2.pool.psycopg2, "connect", lambda *a, **kw: _Conn(opened))
    old = psycopg2.pool.ThreadedConnectionPool(2, 10)
    _burst(old, 6)
    _burst(old, 6)
    assert len(opened) == 2 + 4 + 4 and sum(c.closed for c in opened) == 8   # psycopg2 closes all but 2

    opened.clear()
    pool = _KeepOpenPool(2, 10)
    _burst(pool, 6)
    _burst(pool, 6)
    assert len(opened) == 6 and not any(c.closed for c in opened)          # 4 opened once, then reused
    assert pool.minconn == 2 and len(pool._pool) == 6


def test_it_still_closes_what_it_is_told_to_and_caps_at_maxconn(monkeypatch):
    opened = []
    monkeypatch.setattr(psycopg2.pool.psycopg2, "connect", lambda *a, **kw: _Conn(opened))
    pool = _KeepOpenPool(1, 3)
    conns = [pool.getconn() for _ in range(3)]
    pool.putconn(conns[0], close=True)
    assert conns[0].closed
    conns[1].info.transaction_status = ext.TRANSACTION_STATUS_UNKNOWN          # the server dropped it
    pool.putconn(conns[1])
    assert conns[1].closed
    pool.putconn(conns[2])
    assert not conns[2].closed and pool._pool == [conns[2]]


# The service on fake pools: a full pool waits for a free connection, the live lane is kept for the live path,
# and only a connection idle for a while gets the SELECT 1 check.
import threading  # noqa: E402
import time  # noqa: E402

import psycopg2  # noqa: E402
import pytest  # noqa: E402

from _core import database_service as dbs  # noqa: E402


class _DbConn(_Conn):
    def __init__(self, opened, fail_next=None):
        super().__init__(opened)
        self.status = ext.STATUS_READY
        self.autocommit = False
        self.sql, self.commits = [], 0
        self.fail_next = fail_next

    def cursor(self, cursor_factory=None):
        conn = self

        class _Cursor:
            def execute(self, query, params=None):
                if conn.fail_next:
                    error, conn.fail_next = conn.fail_next, None
                    raise error
                conn.sql.append(query)

            def fetchone(self):
                return {"one": 1}

            def close(self):
                pass

        return _Cursor()

    def commit(self):
        self.commits += 1

    def rollback(self):
        pass


def _service(monkeypatch, opened, default_size=2):
    monkeypatch.setattr(psycopg2.pool.psycopg2, "connect", lambda *a, **kw: _DbConn(opened))
    service = object.__new__(dbs.DatabaseService)
    service._initialized = True
    service._conn_lock = threading.Lock()
    service._taken, service._idle_since = {}, {}
    service._connection_pool = dbs._KeepOpenPool(0, default_size)
    service._lanes = {
        "default": dbs._Lane("default", service._connection_pool, default_size),
        "live": dbs._Lane("live", dbs._AutocommitPool(0, 2), 2),
    }
    return service


def test_a_full_pool_waits_for_a_free_connection_and_then_raises(monkeypatch):
    opened = []
    service = _service(monkeypatch, opened, default_size=1)
    monkeypatch.setattr(dbs.DatabaseService, "_POOL_WAIT_SEC", 0.5)
    held = service.get_connection()
    threading.Timer(0.1, service.put_connection, (held,)).start()
    started = time.monotonic()
    again = service.get_connection()                       # waits for the one connection, no PoolError
    assert again is held and 0.05 < time.monotonic() - started < 0.5
    started = time.monotonic()
    with pytest.raises(psycopg2.pool.PoolError, match="no free default connection after"):
        service.get_connection()
    assert time.monotonic() - started >= 0.45
    service.put_connection(again)
    assert service.get_connection() is held                # the slot came back


def test_the_live_lane_is_free_when_the_shared_pool_is_full_and_runs_autocommit(monkeypatch):
    opened = []
    service = _service(monkeypatch, opened, default_size=2)
    monkeypatch.setattr(dbs.DatabaseService, "_POOL_WAIT_SEC", 0.05)
    paper = [service.get_connection(), service.get_connection()]
    with pytest.raises(psycopg2.pool.PoolError):
        service.get_connection()
    assert service.execute_query("UPDATE x RETURNING id", ("o1",), fetch_one=True, lane="live") == {"one": 1}
    live = [c for c in opened if c not in paper]
    assert len(live) == 1 and live[0].autocommit is True and not any(c.autocommit for c in paper)
    assert live[0].sql == ["UPDATE x RETURNING id"]          # one statement: no SELECT 1 on a new connection
    for conn in paper:
        service.put_connection(conn)
    assert all(lane.slots._value == lane.size for lane in service._lanes.values())


def test_only_a_connection_idle_for_30_s_gets_a_ping(monkeypatch):
    opened = []
    service = _service(monkeypatch, opened)
    clock = [1000.0]
    monkeypatch.setattr(dbs.time, "monotonic", lambda: clock[0])
    service.execute_query("SELECT a")
    service.execute_query("SELECT b")
    clock[0] += 31
    service.execute_query("SELECT c")
    assert len(opened) == 1 and opened[0].sql == ["SELECT a", "SELECT b", "SELECT 1", "SELECT c"]


def test_a_live_lane_connection_is_never_pinged(monkeypatch):
    """Live orders come minutes apart: an idle live connection goes straight to the claim (one round trip)."""
    opened = []
    service = _service(monkeypatch, opened)
    clock = [1000.0]
    monkeypatch.setattr(dbs.time, "monotonic", lambda: clock[0])
    service.execute_query("UPDATE a", lane="live")
    clock[0] += 300
    service.execute_query("UPDATE b", lane="live")
    assert len(opened) == 1 and opened[0].sql == ["UPDATE a", "UPDATE b"]


def test_a_dead_connection_is_discarded_and_the_query_runs_on_a_new_one(monkeypatch):
    opened = []
    service = _service(monkeypatch, opened)
    service.execute_query("SELECT a")
    opened[0].fail_next = psycopg2.OperationalError("server closed the connection unexpectedly")
    assert service.execute_query("SELECT b", fetch_one=True) == {"one": 1}
    assert len(opened) == 2 and opened[0].closed and opened[1].sql == ["SELECT b"]
    assert service._lanes["default"].slots._value == 2 and service._taken == {}
