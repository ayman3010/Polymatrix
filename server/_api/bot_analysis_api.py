"""Analysis tab of the Bots page: every stat for one bot (see _services/bot_analysis.py)."""

import logging

from flask import Blueprint, jsonify, request
from _middleware.auth_middleware import require_auth, get_current_user
from _core.database_service import database_service
from _api.bots_api import _PAPER_FEE_ADJUSTMENT_SQL, _ensure_activated_column
from _services.bot_analysis import analyze

bot_analysis_bp = Blueprint("bot_analysis", __name__, url_prefix="/api")
logger = logging.getLogger(__name__)


@bot_analysis_bp.route("/bots/<strat_instance_id>/analysis", methods=["GET"])
@require_auth
def get_bot_analysis(strat_instance_id):
    """?scope=all (every fill) or run (markets that end after the current run's start, as the t-test)."""
    try:
        user = get_current_user()
        if not user:
            return jsonify({"error": "User not authenticated"}), 401
        user_id = user.get("id")
        scope = request.args.get("scope", "all")
        if scope not in ("all", "run"):
            return jsonify({"error": "scope must be all or run"}), 400
        activated_at_sql = "activated_at" if _ensure_activated_column() else "NULL::timestamptz"
        bot = database_service.execute_query(
            f"""
            SELECT strat_instance_id,
                   COALESCE({activated_at_sql}, create_dt AT TIME ZONE 'UTC') AS since,
                   (SELECT COUNT(*) FROM strategy_instance WHERE user_id = %s) AS trials
            FROM strategy_instance
            WHERE strat_instance_id = %s AND user_id = %s
            """,
            (user_id, strat_instance_id, user_id),
            fetch_one=True,
        )
        if not bot:
            return jsonify({"error": "Bot not found"}), 404
        since_sql = "AND expires_at AT TIME ZONE 'UTC' >= %s" if scope == "run" else ""
        params = (strat_instance_id, user_id) + ((bot["since"],) if scope == "run" else ())
        rows = database_service.execute_query(
            f"""
            SELECT market_slug, outcome, side, pnl, making_amount, taking_amount, triggered_price,
                   liquidity, order_id, expires_at, triggered_at, settled_at,
                   {_PAPER_FEE_ADJUSTMENT_SQL} AS adjustment
            FROM future_orders
            WHERE strat_id = %s AND user_id = %s AND status = 'filled' {since_sql}
            """,
            params,
            fetch_all=True,
        ) or []
        out = analyze(rows, trials=int(bot["trials"] or 1))
        out["scope"] = scope
        out["since"] = bot["since"].isoformat() if bot["since"] else None
        return jsonify(out), 200
    except Exception:
        logger.exception("Failed to analyze bot %s", strat_instance_id)
        return jsonify({"error": "Failed to analyze the bot"}), 500
