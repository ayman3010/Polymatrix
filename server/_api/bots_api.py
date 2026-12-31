"""API route handlers for strategy templates and bot (strategy_instance) endpoints."""

import logging
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from decimal import Decimal
from typing import Optional

from flask import Blueprint, jsonify, request
from _middleware.auth_middleware import require_auth, get_current_user
from _core.database_service import database_service
from _core.object_storage_service import object_storage_service
from _core.service_container import container
from _workers.services.monitoring.order_controller import OrderController
from _services.model_validation_service import (
    model_validation_service,
    ModelValidationInputError,
    ModelValidationContentError,
)
from _services.updown_parameters import (
    default_parameters,
    internal_fields as updown_internal_fields,
    parameter_schema,
    parameter_strategy_id,
    parameters_for_row,
    parameters_from_request,
    snapshot_json,
    UPDOWN_IDS,
)
from _services.bot_runs import bot_runs, close_bot_run, open_bot_run
from _services.edge_test import daily_vol, edge_test
from _services import market_choice
from _services.live_pnl_service import OPEN_FILLS_SQL, live_pnl_service
from _services import bot_twins
from _clients.pmdata_service import (
    archive_covers_slug,
    is_crypto_minute_slug,
    parse_crypto_minute_slug,
    replay_query_matches,
)


bots_bp = Blueprint("bots", __name__, url_prefix="/api")
logger = logging.getLogger(__name__)


def _serialize_strategy_template_row(row: dict) -> dict:
    """JSON-safe strategy row: NUMERIC/Decimal → float so the client gets real numbers, not opaque types."""
    out = dict(row)
    for key, val in out.items():
        if hasattr(val, "isoformat"):
            out[key] = val.isoformat()
        elif isinstance(val, Decimal):
            out[key] = float(val)
        elif isinstance(val, (int, float)) and not isinstance(val, bool):
            out[key] = float(val)
        elif hasattr(val, "__float__") and not isinstance(val, bool):
            out[key] = float(val)
    return out


def _with_parameter_schema(row: dict) -> dict:
    out = _serialize_strategy_template_row(row)
    strategy_id = parameter_strategy_id(out.get("strat_name"))
    if strategy_id is not None:
        out["parameter_strategy_id"] = strategy_id
        out["parameters"] = parameter_schema(strategy_id)
    if strategy_id in UPDOWN_IDS:
        defaults = default_parameters(strategy_id)
        runtime = updown_internal_fields(defaults)
        out["default_low_bound"] = runtime["low_bound"]
        out["default_high_bound"] = runtime["high_bound"]
        out["default_monitor_interval"] = runtime["monitor_interval"]
        out["default_trigger_price"] = runtime["trigger_price"]
        out["default_order_size_usdc"] = runtime["order_size_usdc"]
        out["default_acceleration_horizon_seconds"] = runtime[
            "acceleration_horizon_seconds"
        ]
        out["default_min_acceleration_cents_per_s2"] = runtime[
            "min_acceleration_cents_per_s2"
        ]
    return out


def _serialize_bot_row(row: dict) -> dict:
    out = dict(row)
    ranges = _pop_ranges(out)
    strategy_id = parameter_strategy_id(out.get("strat_name"))
    legacy_execution = strategy_id is not None and not isinstance(
        out.get("updown_parameters"), (dict, str)
    )
    canonical = parameters_for_row(out) if strategy_id is not None else None
    out.pop("updown_parameters", None)
    int_keys = {
        "filled_trades",
        "is_active",
        "won_markets",
        "lost_markets",
        "unresolved_markets",
    }
    for key, val in list(out.items()):
        if hasattr(val, "isoformat"):
            out[key] = val.isoformat()
        elif hasattr(val, "__float__") and key not in int_keys and not isinstance(val, bool):
            out[key] = float(val)
    for key in int_keys:
        if key in out:
            out[key] = int(out.get(key) or 0)
    out["live_trading"] = bool(out.get("live_trading", False))
    # ROI on settled fills: net P&L (after fees and rebates) / USDC spent on those fills.
    resolved_pnl = out.pop("resolved_pnl", None)
    resolved_cost = out.pop("resolved_cost", None)
    out["roi_pct"] = (
        round(resolved_pnl / resolved_cost * 100, 2)
        if resolved_pnl is not None and resolved_cost
        else None
    )
    # Leaderboard totals on fills settled in each range (1H ... All).
    out["ranges"] = ranges
    if strategy_id is not None:
        out["parameter_strategy_id"] = strategy_id
        out["parameters"] = canonical
        out["parameter_schema"] = parameter_schema(strategy_id)
        out["legacy_execution"] = legacy_execution
    return out


def _live_trading_flag(data: dict) -> bool:
    """Checked live trading submits orders. Omitted means paper: a bot trades real money only when asked."""
    if "live_trading" not in data or data.get("live_trading") is None:
        return False
    value = data.get("live_trading")
    if isinstance(value, str):
        return value.strip().lower() not in {"false", "0", "no", "off"}
    return bool(value)


def _merge_field(
    data: dict,
    req_key: str,
    tpl: dict,
    tpl_key: str,
    convert,
    fallback,
):
    """Use request body when req_key is present and value is set; else strategy template; else fallback.

    Missing key or JSON null → template default. (Sending 0 is intentional only if key is present with 0.)
    """
    if req_key in data:
        v = data[req_key]
        if isinstance(v, bool):
            v = None
        if v is not None and v != "":
            try:
                return convert(v)
            except (TypeError, ValueError):
                pass
    tv = tpl.get(tpl_key)
    if tv is not None and tv != "":
        try:
            return convert(tv)
        except (TypeError, ValueError):
            pass
    return fallback


def _merge_optional_float(data: dict, req_key: str, tpl: dict, tpl_key: str):
    """Nullable float: None if template and request both unset."""
    return _merge_field(data, req_key, tpl, tpl_key, float, None)


def _merge_optional_int(data: dict, req_key: str, tpl: dict, tpl_key: str):
    """Nullable int."""
    if req_key in data:
        v = data[req_key]
        if isinstance(v, bool):
            v = None
        if v is not None and v != "":
            try:
                return int(v)
            except (TypeError, ValueError):
                pass
    tv = tpl.get(tpl_key)
    if tv is not None and tv != "":
        try:
            return int(tv)
        except (TypeError, ValueError):
            pass
    return None


def _merge_datetime(data: dict, req_key: str, tpl: dict, tpl_key: str):
    if req_key in data:
        v = data[req_key]
        if v is not None and v != "":
            return v
    return tpl.get(tpl_key)


def _fetch_strategy_instance_for_generation(strat_instance_id: str, user_id: str):
    """Load one strategy_instance row in the same shape used by the worker poller."""
    return database_service.execute_query(
        """
        SELECT
            s.strat_instance_id,
            s.user_id,
            s.strat_name,
            s.low_bound,
            s.high_bound,
            s.monitor_interval,
            s.start_dt,
            s.expire_dt,
            s.cutoff_interval,
            s.price_increase,
            s.trigger_decrease,
            s.create_dt,
            s.trigger_price,
            s.order_size_usdc,
            s.acceleration_horizon_seconds,
            s.min_acceleration_cents_per_s2,
            s.updown_parameters,
            MAX(fo.expires_at) AS last_order_expires_at
        FROM strategy_instance s
        LEFT JOIN future_orders fo ON fo.strat_id = s.strat_instance_id
        WHERE s.strat_instance_id = %s
          AND s.user_id = %s
        GROUP BY
            s.strat_instance_id, s.user_id, s.strat_name, s.low_bound, s.high_bound,
            s.monitor_interval, s.start_dt, s.expire_dt, s.cutoff_interval,
            s.price_increase, s.trigger_decrease, s.create_dt,
            s.trigger_price, s.order_size_usdc,
            s.acceleration_horizon_seconds, s.min_acceleration_cents_per_s2,
            s.updown_parameters
        """,
        (strat_instance_id, user_id),
        fetch_one=True,
    )


@bots_bp.route("/strategies", methods=["GET"])
@require_auth
def get_strategies():
    """Return all strategy templates visible to the current user.

    Returns rows from the `strategy` table where:
      - user_id IS NULL (global templates), OR
      - user_id = current user's ID (user-owned templates)
    """
    try:
        user = get_current_user()
        if not user:
            return jsonify({"error": "User not authenticated"}), 401

        user_id = user.get("id")

        rows = database_service.execute_query(
            """
            SELECT
                strat_id,
                strat_name,
                user_id,
                title,
                description,
                artifact_storage_key,
                default_low_bound,
                default_high_bound,
                default_monitor_interval,
                default_cutoff_interval,
                default_price_increase,
                default_trigger_decrease,
                default_trigger_price,
                default_order_size_usdc,
                default_stop_loss,
                default_acceleration_horizon_seconds,
                default_min_acceleration_cents_per_s2
            FROM strategy
            WHERE user_id IS NULL OR user_id = %s
            ORDER BY strat_name
            """,
            (user_id,),
            fetch_all=True,
        )

        templates = market_choice.group_templates([dict(r) for r in (rows or [])])
        return jsonify([_with_parameter_schema(r) for r in templates]), 200

    except Exception:
        import traceback
        traceback.print_exc()
        return jsonify({"error": "Failed to fetch strategies"}), 500


@bots_bp.route("/strategies/<strat_id>", methods=["DELETE"])
@require_auth
def delete_strategy(strat_id: str):
    """Delete one user-owned strategy template and its user-owned bot instances."""
    try:
        user = get_current_user()
        if not user:
            return jsonify({"error": "User not authenticated"}), 401

        user_id = user.get("id")

        strategy = database_service.execute_query(
            """
            SELECT strat_id, strat_name, user_id, artifact_storage_key
            FROM strategy
            WHERE strat_id = %s AND user_id = %s
            """,
            (strat_id, user_id),
            fetch_one=True,
        )
        if not strategy:
            return jsonify({"error": "Strategy not found"}), 404

        strat_name = strategy.get("strat_name")
        artifact_storage_key = strategy.get("artifact_storage_key")

        database_service.execute_query(
            """
            DELETE FROM strategy_instance
            WHERE user_id = %s AND strat_name = %s
            """,
            (user_id, strat_name),
        )

        database_service.execute_query(
            """
            DELETE FROM strategy
            WHERE strat_id = %s AND user_id = %s
            """,
            (strat_id, user_id),
        )

        if artifact_storage_key and object_storage_service.is_configured():
            try:
                object_storage_service.delete_object(artifact_storage_key)
            except Exception:
                logger.exception(
                    "Failed to delete strategy artifact for strat_id=%s key=%s",
                    strat_id,
                    artifact_storage_key,
                )

        return jsonify({"success": True, "strat_id": strat_id, "strat_name": strat_name}), 200

    except Exception:
        import traceback
        traceback.print_exc()
        return jsonify({"error": "Failed to delete strategy"}), 500


_activated_column_ready = False
_ready_columns: set[str] = set()


def _ensure_timestamp_column(column: str, sql_type: str = "TIMESTAMPTZ") -> bool:
    """Add a nullable strategy_instance column once. True when the column exists.

    Used for pinned_at (migration 024), archived_at (migration 028) and bot_name (TEXT, migration 032).
    ADD COLUMN with no default is a catalog-only change; lock_timeout keeps a busy table
    from blocking the request.
    """
    if column in _ready_columns:
        return True
    try:
        row = database_service.execute_query(
            """
            SELECT 1 FROM information_schema.columns
            WHERE table_name = 'strategy_instance' AND column_name = %s
            """,
            (column,),
            fetch_one=True,
        )
        if not row:
            database_service.execute_query(
                "SET LOCAL lock_timeout = '3s'; "
                f"ALTER TABLE strategy_instance ADD COLUMN IF NOT EXISTS {column} {sql_type} NULL"
            )
        _ready_columns.add(column)
    except Exception:
        logger.exception("Could not add strategy_instance.%s", column)
    return column in _ready_columns


def _ensure_pin_column() -> bool:
    return _ensure_timestamp_column("pinned_at")


def _ensure_archive_column() -> bool:
    return _ensure_timestamp_column("archived_at")


def _ensure_name_column() -> bool:
    return _ensure_timestamp_column("bot_name", "TEXT")


BOT_NAME_MAX = 80


def _bot_name(value) -> Optional[str]:
    """A bot's own name: trimmed, at most BOT_NAME_MAX characters; empty means none (the template name shows)."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("name must be text")
    name = " ".join(value.split())
    if len(name) > BOT_NAME_MAX:
        raise ValueError(f"name must be at most {BOT_NAME_MAX} characters")
    return name or None


def _ensure_activated_column() -> bool:
    """Add strategy_instance.activated_at once (see migration 027). True when the column exists.

    Bots already running are stamped from create_dt, the only start time on record.
    A later pause and start replaces that stamp with the new start.
    """
    global _activated_column_ready
    if _activated_column_ready:
        return True
    try:
        row = database_service.execute_query(
            """
            SELECT 1 FROM information_schema.columns
            WHERE table_name = 'strategy_instance' AND column_name = 'activated_at'
            """,
            fetch_one=True,
        )
        if not row:
            database_service.execute_query(
                "SET LOCAL lock_timeout = '3s'; "
                "ALTER TABLE strategy_instance ADD COLUMN IF NOT EXISTS activated_at TIMESTAMPTZ NULL"
            )
        database_service.execute_query(
            """
            UPDATE strategy_instance
            SET activated_at = create_dt AT TIME ZONE 'UTC'
            WHERE is_active = 1 AND activated_at IS NULL
            """
        )
        _activated_column_ready = True
    except Exception:
        logger.exception("Could not add strategy_instance.activated_at")
    return _activated_column_ready


@bots_bp.route("/bots", methods=["GET"])
@require_auth
def get_bots():
    """Return all strategy_instance rows for the current user, enriched with filled_trades count."""
    try:
        user = get_current_user()
        if not user:
            return jsonify({"error": "User not authenticated"}), 401

        user_id = user.get("id")
        pinned_at_sql = "si.pinned_at" if _ensure_pin_column() else "NULL::timestamptz"
        archived_at_sql = "si.archived_at" if _ensure_archive_column() else "NULL::timestamptz"
        activated_at_sql = "si.activated_at" if _ensure_activated_column() else "NULL::timestamptz"
        bot_name_sql = "si.bot_name" if _ensure_name_column() else "NULL::text"
        twin_id_sql = "si.twin_id" if bot_twins.ensure_twin_column() else "NULL::text"

        # The edge-test rows (about 9,000) come from a 60 s cache, read in parallel with the bot rows: the database
        # is about 100 ms away from the Mac and each query costs about 3 round trips.
        edge_rows = _edge_rows_cached(user_id, activated_at_sql)
        rows = database_service.execute_query(
            f"""
            SELECT
                si.strat_instance_id,
                si.user_id,
                si.strat_name,
                {bot_name_sql} AS bot_name,
                s.title AS strategy_title,
                si.low_bound,
                si.high_bound,
                si.monitor_interval,
                si.start_dt,
                si.expire_dt,
                si.create_dt,
                si.cutoff_interval,
                si.price_increase,
                si.trigger_decrease,
                si.trigger_price,
                si.order_size_usdc,
                si.acceleration_horizon_seconds,
                si.min_acceleration_cents_per_s2,
                si.updown_parameters,
                si.strat_pnl,
                si.stop_loss,
                si.is_active,
                si.live_trading,
                {pinned_at_sql} AS pinned_at,
                {archived_at_sql} AS archived_at,
                {activated_at_sql} AS activated_at,
                {twin_id_sql} AS twin_id,
                COALESCE(ms.filled_trades, 0) AS filled_trades,
                COALESCE(ms.won_markets, 0) AS won_markets,
                COALESCE(ms.lost_markets, 0) AS lost_markets,
                COALESCE(ms.unresolved_markets, 0) AS unresolved_markets,
                ms.resolved_pnl,
                ms.resolved_cost,
                {_range_columns_sql()}
            FROM strategy_instance si
            LEFT JOIN strategy s ON s.strat_name = si.strat_name
            LEFT JOIN (
                SELECT
                    strat_id,
                    COUNT(*) AS filled_trades,
                    COUNT(*) FILTER (WHERE pnl > 0) AS won_markets,
                    COUNT(*) FILTER (WHERE pnl < 0) AS lost_markets,
                    COUNT(*) FILTER (WHERE pnl IS NULL) AS unresolved_markets,
                    SUM(pnl) FILTER (WHERE pnl IS NOT NULL) AS resolved_pnl,
                    SUM(making_amount) FILTER (WHERE pnl IS NOT NULL) AS resolved_cost,
                    {_range_aggregates_sql()}
                FROM (
                    SELECT strat_id, pnl, making_amount, settled_at,
                           {_PAPER_FEE_ADJUSTMENT_SQL} AS adjustment
                    FROM future_orders
                    WHERE status = 'filled'
                      AND strat_id IS NOT NULL
                      AND strat_id IN (SELECT strat_instance_id FROM strategy_instance WHERE user_id = %s)
                ) fills
                GROUP BY strat_id
            ) ms ON ms.strat_id = si.strat_instance_id
            WHERE si.user_id = %s
            ORDER BY si.create_dt DESC
            """,
            (user_id, user_id),
            fetch_all=True,
        )

        out = [_serialize_bot_row(r) for r in (rows or [])]
        if any(not bot.get("strategy_title") for bot in out):
            market_choice.fill_titles(out, _shared_strategy_titles())
        try:
            tests = _edge_tests_from(edge_rows.result(), trials=len(out))
        except Exception:
            logger.exception("Could not compute bot edge tests")
            tests = {}
        for bot in out:
            bot["edge_test"] = tests.get(bot["strat_instance_id"])
        return jsonify(out), 200

    except Exception:
        import traceback
        traceback.print_exc()
        return jsonify({"error": "Failed to fetch bots"}), 500


_EDGE_ROWS_TTL_S = 60.0       # a settlement shows in the edge tests at most this late
_TITLES_TTL_S = 600.0
_edge_rows_cache: dict = {}   # (user_id, activated_at_sql) -> (monotonic time, rows)
_edge_rows_refresh: dict = {}  # same key -> Future of the running read
_titles_cache: dict = {"at": None, "rows": []}
_cache_lock = threading.Lock()
_bots_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="bots-api")


class _Done:
    """A finished value with the Future interface."""

    def __init__(self, value):
        self._value = value

    def result(self):
        return self._value


def _edge_rows_cached(user_id: str, activated_at_sql: str):
    """The edge-test rows of the user: the cached rows at once (a read in the background when they are older than
    the TTL), else a Future of a new read."""
    key = (user_id, activated_at_sql)
    now = time.monotonic()
    with _cache_lock:
        hit = _edge_rows_cache.get(key)
        running = _edge_rows_refresh.get(key)
        if hit is not None and now - hit[0] <= _EDGE_ROWS_TTL_S:
            return _Done(hit[1])
        if running is None:
            running = _bots_pool.submit(_read_edge_rows_into_cache, key)
            _edge_rows_refresh[key] = running
    return _Done(hit[1]) if hit is not None else running


def _read_edge_rows_into_cache(key):
    try:
        rows = _edge_rows(*key)
        with _cache_lock:
            _edge_rows_cache[key] = (time.monotonic(), rows)
        return rows
    finally:
        with _cache_lock:
            _edge_rows_refresh.pop(key, None)


def _shared_strategy_titles() -> list:
    """The shared strategy rows (user_id IS NULL) for the titles; they change only with a deploy."""
    with _cache_lock:
        at, rows = _titles_cache["at"], _titles_cache["rows"]
    if at is not None and time.monotonic() - at <= _TITLES_TTL_S:
        return rows
    rows = database_service.execute_query(
        "SELECT strat_name, user_id, artifact_storage_key, title FROM strategy WHERE user_id IS NULL",
        fetch_all=True,
    ) or []
    with _cache_lock:
        _titles_cache.update(at=time.monotonic(), rows=rows)
    return rows


def _edge_tests(user_id: str, activated_at_sql: str, trials: int) -> dict:
    """edge_test() per bot, on markets that end after the bot's start.

    No bot has a recorded rule-freeze time yet, so the start is activated_at (the current run),
    else create_dt. A market counts once every fill in it is settled.
    """
    return _edge_tests_from(_edge_rows(user_id, activated_at_sql), trials)


def _edge_rows(user_id: str, activated_at_sql: str) -> list:
    """One row per bot and settled market (the input of _edge_tests)."""
    return database_service.execute_query(
        f"""
        SELECT fo.strat_id,
               CASE WHEN {activated_at_sql} IS NULL THEN 'create_dt' ELSE 'activated_at' END AS since_basis,
               COALESCE({activated_at_sql}, si.create_dt AT TIME ZONE 'UTC') AS since,
               SUM(fo.pnl) / SUM(fo.making_amount) AS ret,
               SUM(fo.pnl) AS pnl, SUM(fo.making_amount) AS cost,
               MAX(COALESCE(fo.settled_at, fo.expires_at AT TIME ZONE 'UTC')) AS settled
        FROM future_orders fo
        JOIN strategy_instance si ON si.strat_instance_id = fo.strat_id
        WHERE si.user_id = %s AND fo.status = 'filled'
          AND fo.expires_at AT TIME ZONE 'UTC' >= COALESCE({activated_at_sql}, si.create_dt AT TIME ZONE 'UTC')
        GROUP BY fo.strat_id, since_basis, since, fo.market_slug
        HAVING BOOL_AND(fo.pnl IS NOT NULL) AND SUM(fo.making_amount) > 0
        """,
        (user_id,),
        fetch_all=True,
    ) or []


def _edge_tests_from(rows: list, trials: int) -> dict:
    by_bot: dict = {}
    for row in rows:
        entry = by_bot.setdefault(row["strat_id"], {
            "since_basis": row["since_basis"],
            "since": row["since"].astimezone(timezone.utc).isoformat() if row["since"].tzinfo
            else row["since"].replace(tzinfo=timezone.utc).isoformat(),
            "returns": [],
            "markets": [],
        })
        entry["returns"].append(float(row["ret"]))
        settled = row["settled"]
        if settled is not None:
            settled = settled.astimezone(timezone.utc) if settled.tzinfo else settled.replace(tzinfo=timezone.utc)
        entry["markets"].append((settled, float(row["pnl"]), float(row["cost"])))
    return {
        bot_id: {**edge_test(entry["returns"], trials), **daily_vol(entry["markets"]),
                 "since_basis": entry["since_basis"],
                 "since": entry["since"]}
        for bot_id, entry in by_bot.items()
    }


def _serialize_market_row(row: dict) -> dict:
    out = dict(row)
    for key, val in list(out.items()):
        if hasattr(val, "isoformat"):
            out[key] = val.isoformat()
        elif isinstance(val, Decimal):
            out[key] = float(val)
    return out


# Fee (> 0) or rebate (< 0) in making_amount. Fills since migration 019 store it in
# fee_usdc / rebate_usdc. Older paper fills keep the book VWAP in triggered_price, so
# making_amount - taking_amount * triggered_price gives it; rows whose triggered_price is
# making / taking (live fills before their fee was booked, paper fills before fees) give 0. The tolerance absorbs the
# 6-decimal rounding of triggered_price and the amounts.
_PAPER_FEE_ADJUSTMENT_SQL = """
    CASE
        WHEN fee_usdc IS NOT NULL OR rebate_usdc IS NOT NULL
        THEN COALESCE(fee_usdc, 0) - COALESCE(rebate_usdc, 0)
        WHEN order_id LIKE 'paper-%%' AND triggered_price > 0 AND taking_amount > 0
             AND ABS(making_amount - taking_amount * triggered_price) > 0.000001 * (1 + taking_amount)
        THEN making_amount - taking_amount * triggered_price
        ELSE 0
    END
"""


@bots_bp.route("/bots/<strat_instance_id>/pnl", methods=["GET"])
@require_auth
def get_bot_pnl(strat_instance_id):
    """Cumulative realized PnL, ordered by when fills were settled.

    ``pnl`` = ``trading`` + ``fees`` + ``rebates``: ``fees`` is the taker fee (<= 0, paper and live taker
    fills; live fills before the fee was booked have it in ``trading``) and ``rebates`` the paper maker
    rebate (>= 0). Live rebates (paid as a daily lump) are not in bot PnL.
    """
    try:
        user = get_current_user()
        if not user:
            return jsonify({"error": "User not authenticated"}), 401
        user_id = user.get("id")
        bot = database_service.execute_query(
            """
            SELECT strat_instance_id, create_dt
            FROM strategy_instance
            WHERE strat_instance_id = %s AND user_id = %s
            """,
            (strat_instance_id, user_id),
            fetch_one=True,
        )
        if not bot:
            return jsonify({"error": "Bot not found"}), 404

        rows = database_service.execute_query(
            f"""
            WITH fills AS (
                SELECT settled_at, settlement_time_estimated, pnl,
                       {_PAPER_FEE_ADJUSTMENT_SQL} AS adjustment
                FROM future_orders
                WHERE strat_id = %s AND user_id = %s
                  AND status = 'filled' AND pnl IS NOT NULL
            ),
            settlement_events AS (
                SELECT settled_at, SUM(pnl) AS delta,
                       -SUM(GREATEST(adjustment, 0)) AS fees,
                       SUM(GREATEST(-adjustment, 0)) AS rebates,
                       BOOL_OR(settlement_time_estimated) AS estimated
                FROM fills
                GROUP BY settled_at
            )
            SELECT settled_at,
                   SUM(delta) OVER (ORDER BY settled_at) AS cumulative_pnl,
                   SUM(fees) OVER (ORDER BY settled_at) AS cumulative_fees,
                   SUM(rebates) OVER (ORDER BY settled_at) AS cumulative_rebates,
                   estimated
            FROM settlement_events
            ORDER BY settled_at
            """,
            (strat_instance_id, user_id),
            fetch_all=True,
        ) or []

        def utc_iso(value):
            if value.tzinfo is None:
                value = value.replace(tzinfo=timezone.utc)
            return value.astimezone(timezone.utc).isoformat()

        points = [{
            "at": utc_iso(bot["create_dt"]),
            "pnl": 0.0,
            "trading": 0.0,
            "fees": 0.0,
            "rebates": 0.0,
            "estimated": False,
        }]
        for row in rows:
            pnl = float(row["cumulative_pnl"])
            fees = float(row["cumulative_fees"])
            rebates = float(row["cumulative_rebates"])
            points.append({
                "at": utc_iso(row["settled_at"]),
                "pnl": pnl,
                "trading": pnl - fees - rebates,
                "fees": fees,
                "rebates": rebates,
                "estimated": bool(row["estimated"]),
            })
        runs = []
        for run in bot_runs(strat_instance_id):
            runs.append({
                "started_at": utc_iso(run["started_at"]),
                "stopped_at": utc_iso(run["stopped_at"]) if run["stopped_at"] is not None else None,
            })
        return jsonify({
            "time_basis": "settled_at",
            "points": points,
            "runs": runs,
            "history_has_estimated_times": any(point["estimated"] for point in points),
        }), 200
    except Exception as exc:
        if getattr(exc, "pgcode", None) == "42703":
            return jsonify({"error": "Settlement history migration is required"}), 503
        logger.exception("Failed to fetch PnL history for bot %s", strat_instance_id)
        return jsonify({"error": "Failed to fetch bot PnL history"}), 500


@bots_bp.route("/bots/live-pnl", methods=["GET"])
@require_auth
def get_bots_live_pnl():
    """Live P&L of the user's bots: ``realized`` (settled, ``strat_pnl``) + ``unrealized`` (open fills at the
    market, from the app's own book and Chainlink feeds) = ``total``. Open fills and settled P&L come from one
    read, so a fill counts in one of the two only."""
    try:
        user = get_current_user()
        if not user:
            return jsonify({"error": "User not authenticated"}), 401
        user_id = user.get("id")
        live_pnl_service.ensure_started()
        bots = database_service.execute_query(
            """
            WITH open_fills AS (
                {open_fills}
                  AND fo.strat_id IN (SELECT strat_instance_id FROM strategy_instance WHERE user_id = %s)
            )
            SELECT si.strat_instance_id, si.strat_pnl,
                   COALESCE((SELECT json_agg(to_jsonb(o)) FROM open_fills o
                             WHERE o.strat_id = si.strat_instance_id), '[]'::json) AS fills
            FROM strategy_instance si
            WHERE si.user_id = %s
            """.replace("{open_fills}", OPEN_FILLS_SQL),
            (user_id, user_id),
            fetch_all=True,
        ) or []
        marks = live_pnl_service.mark_fills(fill for bot in bots for fill in (bot.get("fills") or []))
        out = {}
        for bot in bots:
            strat_id = str(bot["strat_instance_id"])
            realized = float(bot.get("strat_pnl") or 0.0)
            mine = [marks[str(fill["id"])] for fill in bot.get("fills") or []]
            value = sum(m["value"] for m in mine)
            cost = sum(m["cost"] for m in mine)
            unrealized = value - cost
            out[strat_id] = {
                "realized": round(realized, 6),
                "unrealized": round(unrealized, 6),
                "total": round(realized + unrealized, 6),
                "unrealized_mid": round(sum(m["mid_value"] for m in mine) - cost, 6),
                "exit_fee": round(sum(m["exit_fee"] for m in mine), 6),
                "open_cost": round(cost, 6),
                "open_fills": len(mine),
                "on_book": sum(1 for m in mine if m["state"] == "book"),
                "resolved": sum(1 for m in mine if m["state"] == "resolved"),
                "pending": sum(1 for m in mine if m["state"] == "pending"),
                "unmarked": sum(1 for m in mine if m["state"] == "unmarked"),
            }
        return jsonify({
            "as_of": datetime.now(timezone.utc).isoformat(),
            "feeds": live_pnl_service.feed_status(),
            "bots": out,
        }), 200
    except Exception:
        logger.exception("Failed to compute live bot P&L")
        return jsonify({"error": "Failed to compute live P&L"}), 500


# Leaderboard ranges, in hours. They match the range chips of the bot P&L chart; "All" has no bound.
# Ranges of the bot leaderboard, in hours. They match the range chips of the bot P&L chart.
_LEADERBOARD_RANGE_HOURS = {"1H": 1, "2H": 2, "6H": 6, "12H": 12, "1D": 24, "1W": 168, "All": None}


def _range_aggregates_sql() -> str:
    """Per-range totals over the ``fills`` rows (needs settled_at, pnl, making_amount, adjustment)."""
    parts = []
    for key, hours in _LEADERBOARD_RANGE_HOURS.items():
        col = key.lower()
        cond = "pnl IS NOT NULL" if hours is None else (
            f"pnl IS NOT NULL AND settled_at >= NOW() - INTERVAL '{int(hours)} hours'"
        )
        parts.append(f"""
                    COUNT(*) FILTER (WHERE {cond}) AS lb_trades_{col},
                    COUNT(*) FILTER (WHERE {cond} AND pnl > 0) AS lb_wins_{col},
                    COUNT(*) FILTER (WHERE {cond} AND pnl < 0) AS lb_losses_{col},
                    SUM(pnl) FILTER (WHERE {cond}) AS lb_pnl_{col},
                    SUM(making_amount) FILTER (WHERE {cond}) AS lb_cost_{col},
                    -SUM(GREATEST(adjustment, 0)) FILTER (WHERE {cond}) AS lb_fees_{col},
                    SUM(GREATEST(-adjustment, 0)) FILTER (WHERE {cond}) AS lb_rebates_{col}""")
    return ",".join(parts)


def _range_columns_sql() -> str:
    """The lb_* columns of the ``ms`` subquery, for the outer SELECT."""
    names = ("trades", "wins", "losses", "pnl", "cost", "fees", "rebates")
    return ", ".join(
        f"ms.lb_{name}_{key.lower()}" for key in _LEADERBOARD_RANGE_HOURS for name in names
    )


def _pop_ranges(out: dict) -> dict:
    """Move the lb_* columns of a bot row into {"1H": {...}, ..., "All": {...}}."""
    def num(value):
        return None if value is None else float(value)

    ranges = {}
    for key in _LEADERBOARD_RANGE_HOURS:
        col = key.lower()
        pnl, cost = num(out.pop(f"lb_pnl_{col}", None)), num(out.pop(f"lb_cost_{col}", None))
        ranges[key] = {
            "trades": int(out.pop(f"lb_trades_{col}", None) or 0),
            "wins": int(out.pop(f"lb_wins_{col}", None) or 0),
            "losses": int(out.pop(f"lb_losses_{col}", None) or 0),
            "pnl": pnl,
            "cost": cost,
            "fees": num(out.pop(f"lb_fees_{col}", None)),
            "rebates": num(out.pop(f"lb_rebates_{col}", None)),
            "roi_pct": round(pnl / cost * 100, 2) if pnl is not None and cost else None,
        }
    return ranges


@bots_bp.route("/bots/<strat_instance_id>/markets", methods=["GET"])
@require_auth
def get_bot_markets(strat_instance_id):
    """One page of a bot's orders, newest window first."""
    try:
        user = get_current_user()
        if not user:
            return jsonify({"error": "User not authenticated"}), 401

        user_id = user.get("id")
        existing = database_service.execute_query(
            """
            SELECT strat_instance_id
            FROM strategy_instance
            WHERE strat_instance_id = %s AND user_id = %s
            """,
            (strat_instance_id, user_id),
            fetch_one=True,
        )
        if not existing:
            return jsonify({"error": "Bot not found"}), 404

        # A page of 200 rows; ?offset= reads the older ones (a bot that trades every window fills 200 rows in
        # about 8 hours).
        try:
            offset = max(0, int(request.args.get("offset", 0)))
        except (TypeError, ValueError):
            return jsonify({"error": "offset must be a whole number"}), 400
        rows = database_service.execute_query(
            """
            SELECT
                id,
                market_slug,
                outcome,
                status,
                pnl,
                making_amount,
                taking_amount,
                triggered_price,
                order_size_usdc,
                expires_at,
                triggered_at
            FROM future_orders
            WHERE strat_id = %s AND user_id = %s
            ORDER BY expires_at DESC NULLS LAST, created_at DESC, id
            LIMIT 200 OFFSET %s
            """,
            (strat_instance_id, user_id, offset),
            fetch_all=True,
        )
        return jsonify([_serialize_market_row(row) for row in (rows or [])]), 200
    except Exception:
        logger.exception("Failed to fetch markets for bot %s", strat_instance_id)
        return jsonify({"error": "Failed to fetch bot markets"}), 500


def _bot_owned_by(strat_instance_id: str, user_id: str):
    return database_service.execute_query(
        """
        SELECT strat_instance_id
        FROM strategy_instance
        WHERE strat_instance_id = %s AND user_id = %s
        """,
        (strat_instance_id, user_id),
        fetch_one=True,
    )


def _bot_fills_for_slug(strat_instance_id: str, user_id: str, slug: str):
    query = """
        SELECT
            id,
            token_id,
            market_slug,
            outcome,
            side,
            status,
            liquidity,
            pnl,
            making_amount,
            taking_amount,
            triggered_price,
            triggered_at,
            {fill_time_source},
            updated_at,
            created_at,
            order_id
        FROM future_orders
        WHERE strat_id = %s
          AND user_id = %s
          AND market_slug = %s
          AND status = 'filled'
        ORDER BY COALESCE(triggered_at, updated_at, created_at) ASC
        """
    params = (strat_instance_id, user_id, slug)
    try:
        return database_service.execute_query(
            query.format(fill_time_source="fill_time_source"), params, fetch_all=True,
        ) or []
    except Exception as exc:
        if getattr(exc, "pgcode", None) != "42703" or "fill_time_source" not in str(exc):
            raise
        return database_service.execute_query(
            query.format(fill_time_source="NULL::text AS fill_time_source"), params, fetch_all=True,
        ) or []


@bots_bp.route("/bots/<strat_instance_id>/replay/markets", methods=["GET"])
@require_auth
def search_bot_replay_markets(strat_instance_id):
    """Replayable markets with fills for a bot owned by the current user."""
    try:
        user = get_current_user()
        if not user:
            return jsonify({"error": "User not authenticated"}), 401
        user_id = user.get("id")
        if not _bot_owned_by(strat_instance_id, user_id):
            return jsonify({"error": "Bot not found"}), 404
        rows = database_service.execute_query(
            """
            SELECT DISTINCT market_slug
            FROM future_orders
            WHERE strat_id = %s AND user_id = %s AND status = 'filled'
            """,
            (strat_instance_id, user_id),
            fetch_all=True,
        ) or []
        query = (request.args.get("q") or "").strip()
        slugs = sorted(
            (row["market_slug"] for row in rows if is_crypto_minute_slug(row.get("market_slug"))),
            key=lambda slug: (-parse_crypto_minute_slug(slug)["start_s"], slug),
        )
        markets = []
        matched_uncovered = False
        for slug in slugs:
            if query and not replay_query_matches(query, slug, slug):
                continue
            if not archive_covers_slug(slug):
                matched_uncovered = True
                continue
            markets.append({"slug": slug, "title": slug})
        result = {"markets": markets}
        if not markets and matched_uncovered:
            result["message"] = "Matching bot fills have no PMData L2 recording on disk."
        return jsonify(result), 200
    except Exception:
        logger.exception("Failed to search replay markets for bot %s", strat_instance_id)
        return jsonify({"error": "Failed to search bot replay markets"}), 500


@bots_bp.route("/bots/<strat_instance_id>/replay", methods=["GET"])
@require_auth
def get_bot_market_replay(strat_instance_id):
    """PMData chart replay for a bot's fills on one market."""
    try:
        user = get_current_user()
        if not user:
            return jsonify({"error": "User not authenticated"}), 401
        user_id = user.get("id")
        slug = (request.args.get("slug") or "").strip()
        if not slug:
            return jsonify({"error": "slug is required"}), 400
        if not _bot_owned_by(strat_instance_id, user_id):
            return jsonify({"error": "Bot not found"}), 404
        fills = _bot_fills_for_slug(strat_instance_id, user_id, slug)
        if not fills:
            return jsonify({"error": "No fills in this market"}), 404
        return jsonify(
            container.trader_service.get_fills_market_replay(slug, fills)
        ), 200
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except LookupError as exc:
        return jsonify({"error": str(exc)}), 404
    except Exception:
        logger.exception("Failed to load bot replay for %s", strat_instance_id)
        return jsonify({"error": "Failed to load market replay"}), 502


@bots_bp.route("/bots/<strat_instance_id>/replay/book", methods=["GET"])
@require_auth
def get_bot_market_replay_book(strat_instance_id):
    """Historical book snapshot for a bot market replay chart."""
    try:
        user = get_current_user()
        if not user:
            return jsonify({"error": "User not authenticated"}), 401
        user_id = user.get("id")
        slug = (request.args.get("slug") or "").strip()
        try:
            ts_ms = int(request.args.get("ts") or "0")
        except ValueError:
            return jsonify({"error": "Invalid timestamp"}), 400
        if not slug or ts_ms <= 0:
            return jsonify({"error": "slug and ts are required"}), 400
        if not _bot_owned_by(strat_instance_id, user_id):
            return jsonify({"error": "Bot not found"}), 404
        fills = _bot_fills_for_slug(strat_instance_id, user_id, slug)
        if not fills:
            return jsonify({"error": "No fills in this market"}), 404
        return jsonify(
            container.trader_service.get_fills_market_replay_book(
                slug, ts_ms, request.args.get("outcome", "up")
            )
        ), 200
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except LookupError as exc:
        return jsonify({"error": str(exc)}), 404
    except Exception:
        logger.exception("Failed to load bot replay book for %s", strat_instance_id)
        return jsonify({"error": "Failed to load historical book"}), 502


@bots_bp.route("/bots", methods=["POST"])
@require_auth
def create_bot():
    """Create a new strategy_instance for the current user (inactive by default)."""
    try:
        user = get_current_user()
        if not user:
            return jsonify({"error": "User not authenticated"}), 401

        user_id = user.get("id")
        data = request.get_json(silent=True) or {}

        strat_name = data.get("strat_name")
        if not strat_name:
            return jsonify({"error": "strat_name is required"}), 400
        try:
            bot_name = _bot_name(data.get("name"))
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        if bot_name is not None and not _ensure_name_column():
            return jsonify({"error": "Bot names are not available yet"}), 503

        templates = database_service.execute_query(
            """
            SELECT
                strat_name, user_id, artifact_storage_key,
                default_low_bound, default_high_bound,
                default_monitor_interval,
                default_cutoff_interval, default_price_increase,
                default_trigger_decrease, default_trigger_price,
                default_order_size_usdc,
                default_acceleration_horizon_seconds,
                default_min_acceleration_cents_per_s2
            FROM strategy
            WHERE user_id IS NULL OR user_id = %s
            """,
            (user_id,),
            fetch_all=True,
        )
        # A global template's coin and window are chosen here: the bot gets the name of that market, and the
        # defaults of the family's template for that window.
        try:
            strat_name, tpl = market_choice.variant(
                strat_name, [dict(t) for t in (templates or [])], data.get("coin"), data.get("interval")
            )
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        if not tpl:
            return jsonify({"error": "Strategy template not found or not accessible"}), 404

        strat_instance_id = str(uuid.uuid4())
        updown_strategy_id = parameter_strategy_id(strat_name)
        updown_parameters = None
        if updown_strategy_id is not None:
            try:
                updown_parameters = parameters_from_request(updown_strategy_id, data)
            except ValueError as exc:
                return jsonify({"error": str(exc)}), 400
        if updown_strategy_id in UPDOWN_IDS:
            runtime_fields = updown_internal_fields(updown_parameters)
            low_bound = runtime_fields["low_bound"]
            high_bound = runtime_fields["high_bound"]
            monitor_interval = runtime_fields["monitor_interval"]
            trigger_price = runtime_fields["trigger_price"]
            order_size_usdc = runtime_fields["order_size_usdc"]
            acceleration_horizon_seconds = runtime_fields[
                "acceleration_horizon_seconds"
            ]
            min_acceleration_cents_per_s2 = runtime_fields[
                "min_acceleration_cents_per_s2"
            ]
        else:
            # Keep non-UpDown/model strategy handling backward compatible.
            low_bound = _merge_field(data, "low_bound", tpl, "default_low_bound", float, 0.0)
            high_bound = _merge_field(data, "high_bound", tpl, "default_high_bound", float, 1.0)
            monitor_interval = _merge_optional_int(data, "monitor_interval", tpl, "default_monitor_interval")
            trigger_price = _merge_optional_float(data, "trigger_price", tpl, "default_trigger_price")
            order_size_usdc = _merge_optional_float(data, "order_size_usdc", tpl, "default_order_size_usdc")
            acceleration_horizon_seconds = None
            min_acceleration_cents_per_s2 = None
            if updown_parameters is not None and "budget_usdc" in updown_parameters:
                order_size_usdc = float(updown_parameters["budget_usdc"])
        start_dt = _merge_datetime(data, "start_dt", tpl, "default_start_dt")
        expire_dt = _merge_datetime(data, "expire_dt", tpl, "default_expire_dt")
        cutoff_interval = _merge_field(data, "cutoff_interval", tpl, "default_cutoff_interval", int, 0)
        price_increase = _merge_field(data, "price_increase", tpl, "default_price_increase", float, 0.0)
        trigger_decrease = _merge_field(data, "trigger_decrease", tpl, "default_trigger_decrease", float, 0.0)

        live_trading = _live_trading_flag(data)
        # The loss (USD, positive) at which the bot stops; null = no stop. Taken from the request, else the template.
        stop_loss = _merge_optional_float(data, "stop_loss", tpl, "default_stop_loss")
        if stop_loss is not None and stop_loss <= 0:
            stop_loss = None

        database_service.execute_query(
            """
            INSERT INTO strategy_instance (
                strat_instance_id, user_id, strat_name,
                low_bound, high_bound, monitor_interval,
                start_dt, expire_dt,
                cutoff_interval, price_increase, trigger_decrease,
                trigger_price, order_size_usdc,
                acceleration_horizon_seconds, min_acceleration_cents_per_s2,
                updown_parameters, is_active, live_trading, stop_loss
            ) VALUES (
                %s, %s, %s,
                %s, %s, %s,
                %s, %s,
                %s, %s, %s,
                %s, %s,
                %s, %s,
                %s::jsonb, 0, %s, %s
            )
            """,
            (
                strat_instance_id, user_id, strat_name,
                low_bound, high_bound, monitor_interval,
                start_dt, expire_dt,
                cutoff_interval, price_increase, trigger_decrease,
                trigger_price, order_size_usdc,
                acceleration_horizon_seconds, min_acceleration_cents_per_s2,
                snapshot_json(updown_parameters) if updown_parameters is not None else None,
                live_trading, stop_loss,
            ),
        )

        if bot_name is not None:
            database_service.execute_query(
                "UPDATE strategy_instance SET bot_name = %s WHERE strat_instance_id = %s AND user_id = %s",
                (bot_name, strat_instance_id, user_id),
            )

        row = database_service.execute_query(
            """
            SELECT
                si.strat_instance_id, si.user_id, si.strat_name,
                si.low_bound, si.high_bound, si.monitor_interval,
                si.start_dt, si.expire_dt, si.create_dt,
                si.cutoff_interval, si.price_increase, si.trigger_decrease,
                si.trigger_price, si.order_size_usdc,
                si.acceleration_horizon_seconds,
                si.min_acceleration_cents_per_s2,
                si.updown_parameters,
                si.is_active,
                si.live_trading,
                si.stop_loss,
                0 AS filled_trades
            FROM strategy_instance si
            WHERE si.strat_instance_id = %s AND si.user_id = %s
            """,
            (strat_instance_id, user_id),
            fetch_one=True,
        )

        if not row:
            return jsonify({"error": "Bot creation failed"}), 500

        out = {**_serialize_bot_row(row), "bot_name": bot_name, "twin_id": None}
        # A paper twin made with its live bot (``twin_of``) is linked at once; the bot stays created if not.
        twin_of = data.get("twin_of")
        if twin_of:
            try:
                bot_twins.link(user_id, strat_instance_id, str(twin_of))
                out["twin_id"] = str(twin_of)
            except (LookupError, ValueError, RuntimeError) as exc:
                out["twin_error"] = str(exc)
        return jsonify(out), 201

    except Exception:
        import traceback
        traceback.print_exc()
        return jsonify({"error": "Failed to create bot"}), 500


def _settings_columns(strategy_id: str, parameters: dict) -> dict:
    """The strategy_instance columns a settings change writes besides updown_parameters."""
    if strategy_id in UPDOWN_IDS:
        return updown_internal_fields(parameters)
    if "budget_usdc" in parameters:
        return {"order_size_usdc": float(parameters["budget_usdc"])}
    return {}


@bots_bp.route("/bots/<strat_instance_id>", methods=["PATCH"])
@require_auth
def update_bot(strat_instance_id):
    """Rename a bot (``{"name": "..."}``; empty shows the template name) or change its settings
    (``{"parameters": {...}}``, checked like a new bot's). New settings apply to the rows made after the change:
    a bot makes its rows about 25 minutes (5 windows of 5 minutes) ahead."""
    try:
        user = get_current_user()
        if not user:
            return jsonify({"error": "User not authenticated"}), 401
        user_id = user.get("id")
        data = request.get_json(silent=True) or {}
        if "name" not in data and "parameters" not in data:
            return jsonify({"error": "Nothing to change: send name or parameters"}), 400
        current = database_service.execute_query(
            "SELECT strat_name FROM strategy_instance WHERE strat_instance_id = %s AND user_id = %s",
            (strat_instance_id, user_id),
            fetch_one=True,
        )
        if not current:
            return jsonify({"error": "Bot not found"}), 404

        sets, values = [], []
        details = None
        if "name" in data:
            try:
                bot_name = _bot_name(data.get("name"))
            except ValueError as exc:
                return jsonify({"error": str(exc)}), 400
            if not _ensure_name_column():
                return jsonify({"error": "Bot names are not available yet"}), 503
            sets.append("bot_name = %s")
            values.append(bot_name)
        if "parameters" in data:
            strategy_id = parameter_strategy_id(current["strat_name"])
            if strategy_id is None:
                return jsonify({"error": "This bot has no editable settings"}), 400
            try:
                parameters = parameters_from_request(strategy_id, {"parameters": data.get("parameters")})
            except ValueError as exc:
                return jsonify({"error": str(exc)}), 400
            settings_sets, settings_values = ["updown_parameters = %s::jsonb"], [snapshot_json(parameters)]
            for column, value in _settings_columns(strategy_id, parameters).items():
                settings_sets.append(f"{column} = %s")
                settings_values.append(value)
            details = parameters

        if sets:
            database_service.execute_query(
                f"UPDATE strategy_instance SET {', '.join(sets)} WHERE strat_instance_id = %s AND user_id = %s",
                (*values, strat_instance_id, user_id),
            )
        twin_id = None
        if details is not None:
            # New settings go to the bot and its linked twin in one statement (the name stays per bot).
            ids = bot_twins.pair_ids(strat_instance_id, user_id)
            twin_id = ids[1] if len(ids) == 2 else None
            log_sql, log_params = bot_twins.event_cte("settings", strat_instance_id, ids, details)
            database_service.execute_query(
                f"""
                WITH changed AS (
                    UPDATE strategy_instance SET {', '.join(settings_sets)}
                    WHERE strat_instance_id IN ({bot_twins.placeholders(ids)}) AND user_id = %s
                    RETURNING strat_instance_id
                ){log_sql}
                SELECT COUNT(*) AS n FROM changed
                """,
                (*settings_values, *ids, user_id, *log_params),
                fetch_one=True,
            )
        return jsonify({"success": True, "strat_instance_id": strat_instance_id, "twin_id": twin_id}), 200
    except Exception:
        logger.exception("Failed to update bot %s", strat_instance_id)
        return jsonify({"error": "Failed to update bot"}), 500


@bots_bp.route("/bots/<strat_instance_id>/activate", methods=["PATCH"])
@require_auth
def activate_bot(strat_instance_id):
    """Set is_active = 1 and generate initial strategy orders for the given bot.

    The database is far from the app (about 0.5 s per query from the Mac), and the first orders need
    Gamma calls, so the reply comes right after the one UPDATE; the orders are made on a thread.
    """
    try:
        user = get_current_user()
        if not user:
            return jsonify({"error": "User not authenticated"}), 401

        user_id = user.get("id")
        activated_set = ", activated_at = NOW()" if _ensure_activated_column() else ""
        # A linked twin starts in the same statement, so both bots get the same activated_at.
        ids = bot_twins.pair_ids(strat_instance_id, user_id)
        log_sql, log_params = bot_twins.event_cte("start", strat_instance_id, ids, changed="started")
        updated = database_service.execute_query(
            f"""
            WITH started AS (
                UPDATE strategy_instance
                SET is_active = 1{activated_set}
                WHERE strat_instance_id IN ({bot_twins.placeholders(ids)}) AND user_id = %s
                  AND is_active IS DISTINCT FROM 1
                RETURNING strat_instance_id
            ){log_sql}
            SELECT strat_instance_id FROM started
            """,
            (*ids, user_id, *log_params),
            fetch_all=True,
        )
        twin_id = ids[1] if len(ids) == 2 else None
        if not updated:
            existing = database_service.execute_query(
                "SELECT 1 FROM strategy_instance WHERE strat_instance_id = %s AND user_id = %s",
                (strat_instance_id, user_id),
                fetch_one=True,
            )
            if not existing:
                return jsonify({"error": "Bot not found"}), 404
            return jsonify({"success": True, "strat_instance_id": strat_instance_id, "is_active": 1,
                            "twin_id": twin_id}), 200

        for row in updated:
            bot_id = str(row["strat_instance_id"])
            try:
                open_bot_run(bot_id)
            except Exception:
                logger.exception("Could not record the start of bot %s", bot_id)
            threading.Thread(
                target=_generate_first_orders, args=(bot_id, user_id), daemon=True,
                name=f"activate-{bot_id}",
            ).start()
        return jsonify({"success": True, "strat_instance_id": strat_instance_id, "is_active": 1,
                        "twin_id": twin_id}), 200

    except Exception:
        import traceback
        traceback.print_exc()
        return jsonify({"error": "Failed to activate bot"}), 500


def _generate_first_orders(strat_instance_id: str, user_id: str) -> None:
    """The first future orders of a bot that was just activated (the monitor makes the later ones)."""
    try:
        strategy_row = _fetch_strategy_instance_for_generation(strat_instance_id, user_id)
        if strategy_row:
            controller = OrderController(monitor_service=None)
            controller.generate_strategy_orders_for_row(dict(strategy_row))
        else:
            logger.warning(
                "Activated bot %s for user %s but could not reload strategy row for order generation",
                strat_instance_id,
                user_id,
            )
    except Exception:
        logger.exception("Order generation failed for activated bot %s", strat_instance_id)


@bots_bp.route("/bots/<strat_instance_id>/deactivate", methods=["PATCH"])
@require_auth
def deactivate_bot(strat_instance_id):
    """Set is_active = 0 for the given strategy_instance (must be owned by current user).

    One statement for the bot, its linked twin and their open orders: each query costs about 0.5 s from the Mac.
    """
    try:
        user = get_current_user()
        if not user:
            return jsonify({"error": "User not authenticated"}), 401

        user_id = user.get("id")
        try:
            close_bot_run(strat_instance_id)
        except Exception:
            logger.exception("Could not record the pause of bot %s", strat_instance_id)
        activated_set = ", activated_at = NULL" if _ensure_activated_column() else ""
        ids = bot_twins.pair_ids(strat_instance_id, user_id)
        log_sql, log_params = bot_twins.event_cte("pause", strat_instance_id, ids, changed="paused")
        rows = database_service.execute_query(
            f"""
            WITH bot AS (
                SELECT strat_instance_id FROM strategy_instance
                WHERE strat_instance_id IN ({bot_twins.placeholders(ids)}) AND user_id = %s
            ), paused AS (
                -- Only the bots that ran; the WHERE is checked again after a concurrent pause, so it logs once.
                UPDATE strategy_instance
                SET is_active = 0{activated_set}
                WHERE strat_instance_id IN (SELECT strat_instance_id FROM bot) AND is_active IS DISTINCT FROM 0
                RETURNING strat_instance_id
            ), orders AS (
                UPDATE future_orders SET is_active = 0
                WHERE strat_id IN (SELECT strat_instance_id FROM bot)
                  AND status NOT IN ('filled', 'cancelled')
            ){log_sql}
            SELECT strat_instance_id FROM bot
            """,
            (*ids, user_id, *log_params),
            fetch_all=True,
        )
        if not rows:
            return jsonify({"error": "Bot not found"}), 404

        return jsonify({"success": True, "strat_instance_id": strat_instance_id, "is_active": 0,
                        "twin_id": ids[1] if len(ids) == 2 else None}), 200

    except Exception:
        import traceback
        traceback.print_exc()
        return jsonify({"error": "Failed to deactivate bot"}), 500


@bots_bp.route("/bots/<strat_instance_id>/pin", methods=["PATCH"])
@require_auth
def pin_bot(strat_instance_id):
    """Pin (``{"pinned": true}``) or unpin a bot. Pinned bots show first in the bot list."""
    try:
        user = get_current_user()
        if not user:
            return jsonify({"error": "User not authenticated"}), 401
        if not _ensure_pin_column():
            return jsonify({"error": "Pinning is not available yet"}), 503
        pinned = bool((request.get_json(silent=True) or {}).get("pinned", True))
        row = database_service.execute_query(
            """
            UPDATE strategy_instance
            SET pinned_at = CASE WHEN %s THEN COALESCE(pinned_at, NOW()) ELSE NULL END
            WHERE strat_instance_id = %s AND user_id = %s
            RETURNING pinned_at
            """,
            (pinned, strat_instance_id, user.get("id")),
            fetch_one=True,
        )
        if not row:
            return jsonify({"error": "Bot not found"}), 404
        pinned_at = row["pinned_at"]
        return jsonify({
            "success": True,
            "strat_instance_id": strat_instance_id,
            "pinned_at": pinned_at.isoformat() if pinned_at else None,
        }), 200
    except Exception:
        logger.exception("Failed to pin bot %s", strat_instance_id)
        return jsonify({"error": "Failed to pin bot"}), 500


@bots_bp.route("/bots/<strat_instance_id>/archive", methods=["PATCH"])
@require_auth
def archive_bot(strat_instance_id):
    """Archive (``{"archived": true}``) or restore a bot. Archived bots are hidden in the bot list."""
    try:
        user = get_current_user()
        if not user:
            return jsonify({"error": "User not authenticated"}), 401
        if not _ensure_archive_column():
            return jsonify({"error": "Archiving is not available yet"}), 503
        archived = bool((request.get_json(silent=True) or {}).get("archived", True))
        row = database_service.execute_query(
            """
            UPDATE strategy_instance
            SET archived_at = CASE WHEN %s THEN COALESCE(archived_at, NOW()) ELSE NULL END
            WHERE strat_instance_id = %s AND user_id = %s
            RETURNING archived_at
            """,
            (archived, strat_instance_id, user.get("id")),
            fetch_one=True,
        )
        if not row:
            return jsonify({"error": "Bot not found"}), 404
        archived_at = row["archived_at"]
        return jsonify({
            "success": True,
            "strat_instance_id": strat_instance_id,
            "archived_at": archived_at.isoformat() if archived_at else None,
        }), 200
    except Exception:
        logger.exception("Failed to archive bot %s", strat_instance_id)
        return jsonify({"error": "Failed to archive bot"}), 500


@bots_bp.route("/bots/<strat_instance_id>/twin", methods=["PATCH"])
@require_auth
def set_bot_twin(strat_instance_id):
    """Link a live bot and a paper bot as twins (``{"twin_id": "<other bot>"}``) or unlink them
    (``{"twin_id": null}``). A link needs the same template, the same settings and the same running state; after
    that, start, pause, a stop-loss stop and settings changes apply to both bots at the same time."""
    try:
        user = get_current_user()
        if not user:
            return jsonify({"error": "User not authenticated"}), 401
        user_id = user.get("id")
        data = request.get_json(silent=True) or {}
        if "twin_id" not in data:
            return jsonify({"error": "Send twin_id (null to unlink)"}), 400
        twin_id = data.get("twin_id")
        if twin_id:
            try:
                bot_twins.link(user_id, strat_instance_id, str(twin_id))
            except LookupError as exc:
                return jsonify({"error": str(exc)}), 404
            except bot_twins.TwinLinkError as exc:
                return jsonify({"error": str(exc)}), 409
            except RuntimeError as exc:
                return jsonify({"error": str(exc)}), 503
            return jsonify({"success": True, "strat_instance_id": strat_instance_id, "twin_id": str(twin_id)}), 200
        former = bot_twins.unlink(user_id, strat_instance_id)
        return jsonify({"success": True, "strat_instance_id": strat_instance_id, "twin_id": None,
                        "former_twin_id": former}), 200
    except Exception:
        logger.exception("Failed to set the twin of bot %s", strat_instance_id)
        return jsonify({"error": "Failed to set twin"}), 500


@bots_bp.route("/bots/<strat_instance_id>/twin-events", methods=["GET"])
@require_auth
def get_bot_twin_events(strat_instance_id):
    """The paired actions of a bot and its twin (link, start, pause, stop_loss, settings, unlink), newest first.
    One row per action, with the one database time both bots got."""
    try:
        user = get_current_user()
        if not user:
            return jsonify({"error": "User not authenticated"}), 401
        return jsonify(bot_twins.events(user.get("id"), strat_instance_id)), 200
    except Exception:
        logger.exception("Failed to read the twin events of bot %s", strat_instance_id)
        return jsonify({"error": "Failed to read twin events"}), 500


@bots_bp.route("/bots/<strat_instance_id>", methods=["DELETE"])
@require_auth
def delete_bot(strat_instance_id):
    """Delete a strategy_instance row (must be owned by current user)."""
    try:
        user = get_current_user()
        if not user:
            return jsonify({"error": "User not authenticated"}), 401

        user_id = user.get("id")

        existing = database_service.execute_query(
            "SELECT strat_instance_id FROM strategy_instance WHERE strat_instance_id = %s AND user_id = %s",
            (strat_instance_id, user_id),
            fetch_one=True,
        )
        if not existing:
            return jsonify({"error": "Bot not found"}), 404

        # The twin of a deleted bot stays, unlinked.
        bot_twins.unlink(user_id, strat_instance_id)
        database_service.execute_query(
            "DELETE FROM strategy_instance WHERE strat_instance_id = %s AND user_id = %s",
            (strat_instance_id, user_id),
        )

        return jsonify({"success": True, "message": "Bot deleted"}), 200

    except Exception:
        import traceback
        traceback.print_exc()
        return jsonify({"error": "Failed to delete bot"}), 500


@bots_bp.route("/strategies/upload-model", methods=["POST"])
@require_auth
def upload_model():
    """Upload a .joblib model file and register it as a strategy template.

    Expects multipart/form-data with:
      - file: the .joblib model bundle
      - title: display title for the strategy
      - description: description of the strategy
    """
    try:
        user = get_current_user()
        if not user:
            return jsonify({"error": "User not authenticated"}), 401

        user_id = user.get("id")

        if "file" not in request.files:
            return jsonify({"error": "No file provided"}), 400

        uploaded_file = request.files["file"]
        title = (request.form.get("title") or "").strip()
        description = (request.form.get("description") or "").strip()

        if not title:
            return jsonify({"error": "Title is required"}), 400
        if not description:
            return jsonify({"error": "Description is required"}), 400

        filename = uploaded_file.filename or ""
        file_bytes = uploaded_file.read()

        try:
            row = model_validation_service.upload(file_bytes, filename, title, description, user_id)
        except ModelValidationInputError as exc:
            return jsonify({"error": str(exc)}), 400
        except ModelValidationContentError as exc:
            return jsonify({"error": str(exc)}), 422

        return jsonify(_serialize_strategy_template_row(row)), 201

    except Exception:
        import traceback
        traceback.print_exc()
        return jsonify({"error": "Failed to upload model"}), 500


@bots_bp.route("/strategies/validate-model", methods=["POST"])
@require_auth
def validate_model():
    """Validate a .joblib model file and run dataset accuracy checks.

    Expects multipart/form-data with:
      - file: the .joblib model bundle

    Returns JSON including:
      - valid
      - feature_columns
      - invalid_columns
      - accuracy_test
    """
    try:
        user = get_current_user()
        if not user:
            return jsonify({"error": "User not authenticated"}), 401

        if "file" not in request.files:
            return jsonify({"error": "No file provided"}), 400

        uploaded_file = request.files["file"]
        filename = uploaded_file.filename or ""
        file_bytes = uploaded_file.read()

        try:
            result = model_validation_service.validate(file_bytes, filename)
        except ModelValidationInputError as exc:
            return jsonify({"error": str(exc)}), 400
        except ModelValidationContentError as exc:
            return jsonify({"error": str(exc)}), 422

        return jsonify(result), 200

    except Exception:
        import traceback
        traceback.print_exc()
        return jsonify({"error": "Failed to validate model"}), 500
