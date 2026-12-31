"""The live rows in the database layer: the one-round-trip claim, ids that a status change keeps, the stop of a
bot with live resting bids, and the rows the reconcile reads after a restart (SQL and row mapping, fake DB)."""
import os
import sys

SERVER_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if SERVER_DIR not in sys.path:
    sys.path.insert(0, SERVER_DIR)

from _services import future_orders_service as fos  # noqa: E402


class _Db:
    def __init__(self, answer=None):
        self.calls, self.answer = [], answer

    def execute_query(self, query, params=None, fetch_one=False, fetch_all=False, lane=None):
        self.calls.append({"sql": " ".join(query.split()), "params": params, "lane": lane})
        return self.answer(query) if callable(self.answer) else self.answer


def _service(monkeypatch, db):
    monkeypatch.setattr(fos, "database_service", db)
    return fos.FutureOrdersService.__new__(fos.FutureOrdersService)


def test_the_checked_claim_is_one_statement_on_the_live_lane(monkeypatch):
    db = _Db({"claimed": True, "bot_found": True, "live_trading": True, "is_active": 1, "stop_loss": 50,
              "strat_pnl": None, "positions": [{"token_id": 7, "taking_amount": 12.82, "making_amount": 5,
                                                "expires_at": "2026-11-01T12:05:00+00:00"}]})
    result = _service(monkeypatch, db).claim_live_order_checked("o1", "s1")
    assert result == {"claimed": True, "live_trading": True, "is_active": True, "stop_loss": 50.0, "strat_pnl": 0.0,
                      "positions": [{"token_id": "7", "shares": 12.82, "cost": 5.0, "ends_at": 1793534700.0}]}
    (call,) = db.calls
    sql = call["sql"]
    assert call["lane"] == "live" and call["params"] == ("s1", "o1", "s1") and sql.count("%s") == 3
    # The claim has the WHERE of claim_live_order.
    claim = sql[sql.index("claimed AS"):sql.index("positions AS")]
    for condition in ("SET status = 'executing'", "fo.status = 'started'", "fo.is_active = 1",
                      "(fo.expires_at IS NULL OR fo.expires_at > CURRENT_TIMESTAMP)",
                      "si.live_trading IS NOT TRUE OR COALESCE(si.is_active, 0) <> 1"):
        assert condition in claim
    # The positions are the rows of stop_loss_view, read only with a stop loss.
    positions = sql[sql.index("positions AS"):]
    for condition in ("bot.stop_loss > 0", "fo.status = 'filled'", "fo.pnl IS NULL", "fo.taking_amount IS NOT NULL",
                      "fo.order_id LIKE 'paper-%%'", "UPPER(COALESCE(s.side, 'BUY')) = 'SELL'"):
        assert condition in positions
    assert "{held}" not in sql and "LEFT JOIN bot ON TRUE" in sql      # one row even for an unknown bot


def test_the_checked_claim_maps_a_refused_claim_and_an_unknown_bot():
    result = fos.FutureOrdersService._claim_checked_result
    assert result({"claimed": False, "bot_found": True, "live_trading": False, "is_active": 0, "stop_loss": None,
                   "strat_pnl": -3, "positions": "[]"}) == {
        "claimed": False, "live_trading": False, "is_active": False, "stop_loss": None, "strat_pnl": -3.0,
        "positions": []}
    assert result({"claimed": False, "bot_found": False, "live_trading": None, "positions": []}) is None
    assert result(None) is None
    # A row claimed for an unknown bot is still reported claimed, so the caller can release it.
    assert result({"claimed": True, "bot_found": False, "live_trading": None, "positions": None})["claimed"] is True


def test_a_status_change_never_erases_the_clob_id(monkeypatch):
    db = _Db({"id": "o1"})
    assert _service(monkeypatch, db).update_future_order_status("o1", "cancelled") is True
    sql = db.calls[0]["sql"]
    assert "order_id = COALESCE(%s, fo.order_id)" in sql
    assert "polymarket_order_id = COALESCE(%s, fo.polymarket_order_id)" in sql
    assert db.calls[0]["params"][3:5] == (None, None)


def test_the_stop_keeps_the_rows_with_a_live_resting_bid(monkeypatch):
    from _services import bot_twins
    monkeypatch.setattr(bot_twins, "pair_ids", lambda strat_id, user_id=None, create=True: [strat_id])
    rows = [{"id": "r1", "clob_order_id": None, "kind": "cancelled"},
            {"id": "r2", "clob_order_id": "0xbid", "kind": "live_resting"}]
    db = _Db(lambda query: rows if "WITH stopped AS" in query else None)
    service = _service(monkeypatch, db)
    assert service.stop_strategy_with_resting("s1") == {
        "cancelled": ["r1"], "live_resting": [{"row_id": "r2", "clob_order_id": "0xbid"}]}
    assert service.stop_strategy("s1") == ["r1"]
    sql = db.calls[0]["sql"]
    cancelled = sql[sql.index("cancelled AS"):sql.index("resting AS")]
    assert "AND NOT ( fo.polymarket_order_id IS NOT NULL AND fo.polymarket_order_id NOT LIKE 'paper-%%'" in cancelled
    assert "rs.live_trading = FALSE" in cancelled and "DELETE" not in sql


def test_a_resting_placement_marks_its_row(monkeypatch):
    db = _Db({"id": "o1"})
    service = _service(monkeypatch, db)
    assert service.mark_resting_placement("o1", "0xbid") is True
    assert service.mark_resting_placement("o1", "paper-o1-1") is False and len(db.calls) == 1
    sql = db.calls[0]["sql"]
    assert sql.startswith("UPDATE future_orders SET polymarket_order_id = %s")
    assert "status IN ('pending', 'loaded', 'started')" in sql and "status =" not in sql.split("WHERE")[0]


def test_the_reconcile_reads_live_rows_in_flight_and_recent_failed_rows_with_an_id(monkeypatch):
    db = _Db([{"id": "o1", "status": "executing", "clob_order_id": None}])
    assert _service(monkeypatch, db).live_rows_to_reconcile() == [{"id": "o1", "status": "executing",
                                                                    "clob_order_id": None}]
    sql = db.calls[0]["sql"]
    assert sql.startswith("SELECT fo.*, si.live_trading") and "AS clob_order_id" in sql
    assert "si.live_trading IS DISTINCT FROM FALSE" in sql and "fo.status = 'executing'" in sql
    assert "fo.status = 'failed' AND COALESCE(fo.order_id, fo.polymarket_order_id) IS NOT NULL" in sql
    assert "INTERVAL '24 hours'" in sql and db.calls[0]["params"] is None
    # The 24 h limit holds for the 'executing' rows too: an old one is not polled again at every restart.
    assert "AND fo.updated_at > CURRENT_TIMESTAMP - INTERVAL '24 hours' AND ( fo.status = 'executing'" in sql
