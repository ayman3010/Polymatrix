"""Trades and misses of one bot (Analysis tab of the Bots page).

A trade is a filled order (future_orders). A miss is an order that reached the exchange (live) or landed after its
drawn hold (paper) and bought nothing (bot_decisions, copied from the box log by deploy/box/decision_shipper.py), or
an order that failed. Signals that sent no order (ask above the limit, gap too small, ...) are left out.
With retry_at_fair, a first order that bought nothing stays a miss when its retry (attempt 2) fills: the fill rate
counts first orders only, and the retries have counts of their own.
The code is here and not in _services so that a change does not restart the order-book worker on the box.
"""

import logging
from datetime import datetime, timezone

from flask import Blueprint, jsonify, request
from _middleware.auth_middleware import require_auth, get_current_user
from _core.database_service import database_service
from _api.bots_api import _ensure_activated_column, _PAPER_FEE_ADJUSTMENT_SQL
from _api.bot_execution import execution, summarize
from _api.bot_execution_history import enrich_decisions

bot_trades_bp = Blueprint("bot_trades", __name__, url_prefix="/api")
logger = logging.getLogger(__name__)

MAX_EVENTS = 1000
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
# Why an order bought nothing: NULL when it bought, 'skip' when no order went out (not shown).
REASON_SQL = """
    CASE
        WHEN status = 'sent' AND COALESCE(outcome, '') IN ('filled', 'unresolved') THEN NULL
        WHEN status = 'sent' AND COALESCE(outcome, '') IN ('stake_cap', 'not_sent', 'stop_loss') THEN 'skip'
        WHEN status = 'sent' AND mode = 'live' AND post_ms IS NULL THEN 'skip'
        WHEN status = 'sent' THEN COALESCE(outcome, 'failed')
        WHEN status = 'no_stale_ask' AND fill_ms IS NOT NULL THEN 'ask_gone'
        WHEN status = 'expired' THEN 'expired'
        ELSE 'skip'
    END
"""


def _iso(value):
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def _f(value):
    return None if value is None else float(value)


def _decisions(strat_id, since, kind, reason, limit):
    """(rows, counts by reason, table exists) of the bot's orders; the rows only of `kind` and `reason`.
    Empty before the shipper made the table."""
    since_sql = "AND decided_at >= %s" if since else ""
    params = (strat_id,) + ((since,) if since else ())
    filter_sql, filter_params = "", ()
    if kind == "trade":
        filter_sql = "AND reason IS NULL"
    elif kind == "miss":
        filter_sql = "AND reason IS NOT NULL"
    if reason:
        filter_sql += " AND reason = %s"
        filter_params = (reason,)
    orders = f"""(SELECT *, {REASON_SQL} AS reason FROM bot_decisions WHERE strat_id = %s {since_sql}) d
                 WHERE reason IS DISTINCT FROM 'skip'"""
    try:
        counts = database_service.execute_query(
            f"""SELECT reason, COALESCE(to_jsonb(d)->>'attempt', '1')::int AS attempt, COUNT(*) AS n
                FROM {orders} GROUP BY 1, 2""", params, fetch_all=True,
        ) or []
        rows = database_service.execute_query(
            f"""SELECT row_id, decided_at, side, market_slug, mode, status, outcome, reason, fair, limit_price, ask,
                       seconds_left, l_ms, hold_ms, ask_age_ms, book_events, stake_usdc, fill_shares, fill_spent,
                       sim_shares, sim_avg_price, post_ms, outcome_ms, fill_ms,
                       COALESCE(to_jsonb(d)->>'attempt', '1')::int AS attempt,
                       to_jsonb(d)->'execution' AS execution
                FROM {orders} {filter_sql}
                ORDER BY decided_at DESC LIMIT %s""",
            params + filter_params + (limit,), fetch_all=True,
        ) or []
    except Exception as e:
        if "bot_decisions" not in str(e):
            raise
        return [], [], False
    return rows, counts, True


def build(fills, failed, decisions, counts, has_log, kind, reason):
    """The events (newest first) and the summary of the page."""
    if counts:
        failed = []                      # a bot with a decision log has its failed orders there
    fills_by_row = {str(f["id"]): f for f in fills}
    events = []

    def trade(f, decision=None):
        cost = _f(f["making_amount"]) or 0.0
        shares = _f(f["taking_amount"])
        price = _f(f["triggered_price"])
        if (price is None or price <= 0) and shares:
            price = cost / shares
        event = {
            "kind": "trade", "reason": None, "at": _iso(f["triggered_at"] or f["created_at"]),
            "market_slug": f["market_slug"], "side": (f["outcome"] or "").capitalize() or None,
            "mode": "paper" if str(f["order_id"] or "").startswith("paper-") else "live",
            "price": price, "shares": shares, "cost": cost, "pnl": _f(f["pnl"]),
            "liquidity": f["liquidity"],
        }
        if decision:
            event.update(_decision_fields(decision))
        event["execution"] = execution(event, decision, f)
        return event

    used = set()
    misses_by_reason = {}
    for d in decisions:
        why = d["reason"]
        fill = fills_by_row.get(str(d["row_id"]))
        if why is None and fill is not None and d["row_id"] not in used:
            used.add(d["row_id"])
            events.append(trade(fill, d))
            continue
        if why is None:
            why = "unresolved" if d["outcome"] == "unresolved" else "no_fill_row"
        events.append({
            "kind": "miss", "reason": why, "at": _iso(d["decided_at"]), "market_slug": d["market_slug"],
            "side": {"U": "Up", "D": "Down"}.get(d["side"], d["side"]), "mode": d["mode"],
            "price": None, "shares": None, "cost": None, "pnl": None, "liquidity": None,
            **_decision_fields(d),
        })
    for event, decision in zip(events, decisions):
        if "execution" not in event:
            event["execution"] = execution(event, decision)
    # Fills with no decision line: other bots, or older than the copied log.
    events.extend(trade(f) for f in fills if str(f["id"]) not in used)
    for f in failed:
        events.append({
            "kind": "miss", "reason": "order_failed", "at": _iso(f["triggered_at"] or f["updated_at"]),
            "market_slug": f["market_slug"], "side": (f["outcome"] or "").capitalize() or None,
            "mode": "paper" if str(f["order_id"] or "").startswith("paper-") else "live",
            "price": None, "shares": None, "cost": _f(f["order_size_usdc"]), "pnl": None, "liquidity": None,
        })

    # Counts over the whole scope, not only the events shown.
    for c in counts:
        if c["reason"] is not None:
            misses_by_reason[c["reason"]] = misses_by_reason.get(c["reason"], 0) + int(c["n"])
    if failed:
        misses_by_reason["order_failed"] = misses_by_reason.get("order_failed", 0) + len(failed)
    if not has_log:
        misses_by_reason = {"order_failed": len(failed)} if failed else {}
    first = [c for c in counts if int(c.get("attempt") or 1) == 1]
    retries = [c for c in counts if int(c.get("attempt") or 1) == 2]
    sent = sum(int(c["n"]) for c in first)
    sent_filled = sum(int(c["n"]) for c in first if c["reason"] is None)
    summary = {
        "decisions": sent,
        "sent": sent,
        "sent_filled": sent_filled,
        "fill_rate": sent_filled / sent if sent else None,
        "retries": sum(int(c["n"]) for c in retries),
        "retries_filled": sum(int(c["n"]) for c in retries if c["reason"] is None),
        "trades": len(fills),
        "misses": sum(misses_by_reason.values()),
        "reasons": sorted(({"reason": k, "count": v} for k, v in misses_by_reason.items()),
                          key=lambda r: -r["count"]),
        "has_decision_log": has_log,
    }

    for event in events:
        if "execution" not in event:
            event["execution"] = execution(event)
    summary["execution"] = summarize(events)
    events.sort(key=lambda e: datetime.fromisoformat(e["at"]) if e["at"] else _EPOCH, reverse=True)
    if kind != "all":
        events = [e for e in events if e["kind"] == kind]
    if reason:
        events = [e for e in events if e["reason"] == reason]
    return {"summary": summary, "events": events[:MAX_EVENTS]}


def _hold_ms(d):
    """Taker hold: live, post to the exchange's answer (hold plus one round trip, as the Performance tab's
    exchange hold); paper, the hold the bot drew, once its order landed (fill_ms) or the market ended first.
    None for a decision with no order."""
    if d["mode"] == "live":
        post, answer = _f(d.get("post_ms")), _f(d.get("outcome_ms"))
        return answer - post if post is not None and answer is not None and answer >= post else None
    landed = d.get("fill_ms") is not None or d["status"] in ("sent", "expired")
    return _f(d["hold_ms"]) if landed else None


def _decision_fields(d):
    fair, ask = _f(d["fair"]), _f(d["ask"])
    return {
        "fair": fair, "limit": _f(d["limit_price"]), "ask": ask,
        "gap": None if fair is None or ask is None else fair - ask,
        "seconds_left": _f(d["seconds_left"]), "l_ms": _f(d["l_ms"]), "hold_ms": _hold_ms(d),
        "ask_age_ms": _f(d["ask_age_ms"]), "book_events": d["book_events"], "stake": _f(d["stake_usdc"]),
        "attempt": int(d.get("attempt") or 1),
    }


@bot_trades_bp.route("/bots/<strat_instance_id>/trades", methods=["GET"])
@require_auth
def get_bot_trades(strat_instance_id):
    """?scope=all|run, kind=all|trade|miss, reason=<miss reason>."""
    try:
        user = get_current_user()
        if not user:
            return jsonify({"error": "User not authenticated"}), 401
        user_id = user.get("id")
        scope = request.args.get("scope", "all")
        kind = request.args.get("kind", "all")
        reason = request.args.get("reason") or None
        if scope not in ("all", "run") or kind not in ("all", "trade", "miss"):
            return jsonify({"error": "scope must be all or run; kind all, trade or miss"}), 400
        activated_at_sql = "activated_at" if _ensure_activated_column() else "NULL::timestamptz"
        bot = database_service.execute_query(
            f"""SELECT COALESCE({activated_at_sql}, create_dt AT TIME ZONE 'UTC') AS since
                FROM strategy_instance WHERE strat_instance_id = %s AND user_id = %s""",
            (strat_instance_id, user_id), fetch_one=True,
        )
        if not bot:
            return jsonify({"error": "Bot not found"}), 404
        since = bot["since"] if scope == "run" else None
        if since is not None:
            since = since.replace(tzinfo=timezone.utc) if since.tzinfo is None else since.astimezone(timezone.utc)
        since_sql = "AND triggered_at AT TIME ZONE 'UTC' >= %s" if since else ""
        params = (strat_instance_id, user_id) + ((since,) if since else ())
        orders = database_service.execute_query(
            f"""SELECT id, status, market_slug, outcome, triggered_at, created_at, updated_at, triggered_price,
                       making_amount, taking_amount, order_size_usdc, pnl, liquidity, order_id,
                       {_PAPER_FEE_ADJUSTMENT_SQL} AS net_fees,
                       (fee_usdc IS NOT NULL OR rebate_usdc IS NOT NULL OR
                        (order_id LIKE 'paper-%%' AND triggered_price > 0 AND taking_amount > 0)) AS fees_known
                FROM future_orders
                WHERE strat_id = %s AND user_id = %s AND status IN ('filled', 'failed') {since_sql}
                ORDER BY COALESCE(triggered_at, created_at) DESC""",
            params, fetch_all=True,
        ) or []
        fills = [o for o in orders if o["status"] == "filled"]
        failed = [o for o in orders if o["status"] == "failed"]
        decisions, counts, has_log = _decisions(strat_instance_id, since, "all", None, None)
        enrich_decisions(decisions)
        out = build(fills, failed, decisions, counts, has_log, kind, reason)
        out["scope"] = scope
        return jsonify(out), 200
    except Exception:
        logger.exception("Failed to list trades of bot %s", strat_instance_id)
        return jsonify({"error": "Failed to list the bot's trades"}), 500
