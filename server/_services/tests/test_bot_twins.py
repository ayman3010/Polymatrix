"""Linked twins: the link rules, and (with a test database) the paired start, pause, stop and settings change.

The database tests run only when TWIN_TEST_DATABASE_URL names an empty test database with db_setup/schema.sql
and the migrations up to 040 applied (041 is added by the code itself). They write and delete rows there.
"""
import os
import sys
from datetime import datetime

import pytest

SERVER_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if SERVER_DIR not in sys.path:
    sys.path.insert(0, SERVER_DIR)

from _services import bot_twins  # noqa: E402

PARAMS = {"margin_cents": 3, "budget_usdc": 5}


def _row(bot_id, live, **extra):
    return {"strat_instance_id": bot_id, "strat_name": "btc_lab_staleask_15m", "live_trading": live,
            "is_active": 1, "twin_id": None, "updown_parameters": PARAMS, **extra}


def test_a_pair_is_one_live_and_one_paper_bot_with_the_same_template_settings_and_state():
    bot_twins.check_link(_row("a", True), _row("b", False))
    from decimal import Decimal
    bot_twins.check_link(_row("a", True, start_dt=datetime(2026, 10, 1)), _row("b", False, start_dt=datetime(2026, 10, 2)))
    bot_twins.check_link(_row("a", True, stop_loss=Decimal("50.00000000")), _row("b", False, stop_loss=50))
    bot_twins.check_link(_row("a", True, twin_id="b"), _row("b", False, twin_id="a"))   # linked again: no change
    cases = [
        (_row("a", True), _row("a", True), "own twin"),
        (_row("a", True), _row("b", True), "one live bot and one paper bot"),
        (_row("a", True), _row("b", False, strat_name="btc_lab_staleask_5m"), "different templates"),
        (_row("a", True, twin_id="c"), _row("b", False), "linked to another twin"),
        (_row("a", True), _row("b", False, is_active=0), "same state"),
        (_row("a", True, stop_loss=50), _row("b", False, stop_loss=5), "stop_loss"),
        (_row("a", True), _row("b", False, start_dt=datetime(2099, 1, 1)), "start_dt"),
        (_row("a", True), _row("b", False, updown_parameters={**PARAMS, "margin_cents": 2}), "margin_cents"),
    ]
    # An older snapshot with no buys, buy_gap_s ... keys trades with their defaults: same settings.
    bot_twins.check_link(_row("a", True, updown_parameters={**PARAMS, "buys": 1, "buy_gap_s": 60, "vol_scale": 1.0}),
                         _row("b", False))
    for a, b, message in cases:
        with pytest.raises(bot_twins.TwinLinkError, match=message):
            bot_twins.check_link(a, b)


def test_the_event_log_is_written_only_for_a_pair(monkeypatch):
    monkeypatch.setattr(bot_twins, "ensure_events_table", lambda: True)
    assert bot_twins.event_cte("start", "a", ["a"]) == ("", ())
    sql, params = bot_twins.event_cte("start", "a", ["a", "b"], changed="started")
    assert "INSERT INTO bot_twin_events" in sql and "EXISTS (SELECT 1 FROM started)" in sql
    assert sql.count("%s") == len(params) and params == ("start", "a", None, "a", "b")


DB_URL = os.environ.get("TWIN_TEST_DATABASE_URL")
USER = "twin-test-user"


@pytest.fixture
def api(monkeypatch):
    if not DB_URL:
        pytest.skip("TWIN_TEST_DATABASE_URL is not set")
    os.environ["DATABASE_URL"] = DB_URL
    from flask import Flask
    from _core.database_service import database_service as db
    from _services import auth_service as auth_module
    from _api import bots_api

    monkeypatch.setattr(auth_module.auth_service, "get_user_from_token", lambda token: {"id": USER})
    monkeypatch.setattr(bots_api, "_generate_first_orders", lambda *args: None)
    monkeypatch.setattr(bots_api, "_edge_tests", lambda *args, **kwargs: {})
    db.execute_query(
        "INSERT INTO users (id, email, password_hash, wallet_address) VALUES (%s, %s, 'x', %s) ON CONFLICT DO NOTHING",
        (USER, "twin@test", "0x" + "1" * 40))
    app = Flask(__name__)
    app.register_blueprint(bots_api.bots_bp)
    client = app.test_client()
    yield client, db
    bot_twins.ensure_events_table()
    db.execute_query("DELETE FROM bot_twin_events WHERE source_id IN "
                     "(SELECT strat_instance_id FROM strategy_instance WHERE user_id = %s)", (USER,))
    db.execute_query("DELETE FROM strategy_instance WHERE user_id = %s", (USER,))


def _call(client, method, path, body=None):
    response = client.open(path, method=method, json=body, headers={"Authorization": "Bearer t"})
    return response.status_code, response.get_json()


def _bots(db):
    rows = db.execute_query(
        "SELECT strat_instance_id, is_active, activated_at, twin_id, updown_parameters, order_size_usdc "
        "FROM strategy_instance WHERE user_id = %s", (USER,), fetch_all=True)
    return {r["strat_instance_id"]: r for r in rows}


def _events(db):
    return db.execute_query(
        "SELECT action, source_id, live_id, paper_id, at FROM bot_twin_events WHERE live_id IN "
        "(SELECT strat_instance_id FROM strategy_instance WHERE user_id = %s) ORDER BY id", (USER,), fetch_all=True)


def test_a_linked_pair_starts_pauses_stops_and_changes_settings_together(api):
    client, db = api
    status, live = _call(client, "POST", "/api/bots", {"strat_name": "btc_lab_staleask_15m", "live_trading": True,
                                                       "parameters": PARAMS})
    assert status == 201, live
    status, paper = _call(client, "POST", "/api/bots", {"strat_name": "btc_lab_staleask_15m", "live_trading": False,
                                                        "parameters": PARAMS, "twin_of": live["strat_instance_id"]})
    assert status == 201 and paper["twin_id"] == live["strat_instance_id"], paper
    a, b = live["strat_instance_id"], paper["strat_instance_id"]
    assert _bots(db)[a]["twin_id"] == b and _bots(db)[b]["twin_id"] == a
    status, listed = _call(client, "GET", "/api/bots")
    assert status == 200 and {x["strat_instance_id"]: x["twin_id"] for x in listed} == {a: b, b: a}

    assert _call(client, "PATCH", f"/api/bots/{b}/activate")[0] == 200
    bots = _bots(db)
    assert bots[a]["is_active"] == bots[b]["is_active"] == 1
    assert bots[a]["activated_at"] == bots[b]["activated_at"] is not None
    first_start = bots[a]["activated_at"]
    assert _call(client, "PATCH", f"/api/bots/{a}/activate")[0] == 200     # already running: no second event

    assert _call(client, "PATCH", f"/api/bots/{b}", {"parameters": {**PARAMS, "margin_cents": 2}})[0] == 200
    bots = _bots(db)
    assert bots[a]["updown_parameters"]["margin_cents"] == bots[b]["updown_parameters"]["margin_cents"] == 2
    assert _call(client, "PATCH", f"/api/bots/{a}", {"name": "Live 15c"})[0] == 200   # the name stays per bot

    assert _call(client, "PATCH", f"/api/bots/{a}/deactivate")[0] == 200
    assert _call(client, "PATCH", f"/api/bots/{a}/deactivate")[0] == 200   # already paused: no second event
    bots = _bots(db)
    assert bots[a]["is_active"] == bots[b]["is_active"] == 0

    assert _call(client, "PATCH", f"/api/bots/{a}/activate")[0] == 200
    from _services.future_orders_service import FutureOrdersService
    FutureOrdersService().stop_strategy(b)                                  # the paper twin hits its stop loss
    FutureOrdersService().stop_strategy(a)                                  # the live bot too: no second event
    bots = _bots(db)
    assert bots[a]["is_active"] == bots[b]["is_active"] == 0

    # A settled P&L at the stop: the monitor makes no rows for that bot, so it stops the pair.
    assert _call(client, "PATCH", f"/api/bots/{a}/activate")[0] == 200
    db.execute_query("UPDATE strategy_instance SET stop_loss = 5, strat_pnl = -6 WHERE strat_instance_id = %s", (b,))
    from _workers.services.monitoring.order_controller import OrderController
    OrderController(monitor_service=None).stop_linked_bots_past_stop()
    bots = _bots(db)
    assert bots[a]["is_active"] == bots[b]["is_active"] == 0
    db.execute_query("UPDATE strategy_instance SET stop_loss = NULL, strat_pnl = NULL WHERE strat_instance_id = %s", (b,))

    events = _events(db)
    assert [(e["action"], e["source_id"]) for e in events] == [
        ("link", b), ("start", b), ("settings", b), ("pause", a), ("start", a), ("stop_loss", b),
        ("start", a), ("stop_loss", b)]
    assert all(e["live_id"] == a and e["paper_id"] == b for e in events)
    assert events[1]["at"] == first_start                                  # one time for both bots and the log
    status, listed_events = _call(client, "GET", f"/api/bots/{a}/twin-events")
    assert status == 200 and [e["action"] for e in listed_events][0] == "stop_loss"

    status, body = _call(client, "PATCH", f"/api/bots/{a}/twin", {"twin_id": None})
    assert status == 200 and body["former_twin_id"] == b
    assert _bots(db)[a]["twin_id"] is None and _bots(db)[b]["twin_id"] is None
    assert _call(client, "PATCH", f"/api/bots/{a}/activate")[0] == 200      # unlinked: only this bot starts
    bots = _bots(db)
    assert bots[a]["is_active"] == 1 and bots[b]["is_active"] == 0
    status, body = _call(client, "PATCH", f"/api/bots/{a}/twin", {"twin_id": b})
    assert status == 409 and "same state" in body["error"]
    assert _call(client, "PATCH", f"/api/bots/{a}/deactivate")[0] == 200
    assert _call(client, "PATCH", f"/api/bots/{a}/twin", {"twin_id": b})[0] == 200

    assert _call(client, "DELETE", f"/api/bots/{a}")[0] == 200             # the twin stays, unlinked
    assert _bots(db)[b]["twin_id"] is None
