"""Linked twins: a live bot and its paper twin act as one pair.

Start, pause, a stop-loss stop and a settings change on one bot apply to both bots in the same SQL statement,
so both get the same database time (NOW() is the transaction start). Each paired action writes one row in
bot_twin_events with that time, so a comparison can check that both bots ran the same windows. The name, pin
and archive stay per bot.
"""
from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence

from _core.database_service import database_service
from _services.updown_parameters import normalize_parameters, parameter_strategy_id, parameters_for_row

logger = logging.getLogger(__name__)

_twin_column_ready = False
_events_table_ready = False
_column_checked_at = 0.0
COLUMN_RECHECK_S = 60.0


def twin_column_exists() -> bool:
    """True when strategy_instance.twin_id exists. Reads the catalog only (no DDL, so no lock on the bot table):
    the worker's stop-loss path uses this. A missing column is checked again after COLUMN_RECHECK_S."""
    global _twin_column_ready, _column_checked_at
    if _twin_column_ready:
        return True
    now = time.monotonic()
    if _column_checked_at and now - _column_checked_at < COLUMN_RECHECK_S:
        return False
    row = database_service.execute_query(
        "SELECT 1 FROM information_schema.columns WHERE table_name = 'strategy_instance' AND column_name = 'twin_id'",
        fetch_one=True,
    )
    _column_checked_at = now          # only after a read that worked: a failed read raises
    _twin_column_ready = bool(row)
    return _twin_column_ready


def ensure_twin_column() -> bool:
    """Add strategy_instance.twin_id once (migration 041). True when the column exists."""
    global _twin_column_ready
    if _twin_column_ready:
        return True
    try:
        row = database_service.execute_query(
            """
            SELECT 1 FROM information_schema.columns
            WHERE table_name = 'strategy_instance' AND column_name = 'twin_id'
            """,
            fetch_one=True,
        )
        if not row:
            database_service.execute_query(
                "SET LOCAL lock_timeout = '3s'; "
                "ALTER TABLE strategy_instance ADD COLUMN IF NOT EXISTS twin_id TEXT NULL"
            )
        _twin_column_ready = True
    except Exception:
        logger.exception("Could not add strategy_instance.twin_id")
    return _twin_column_ready


def ensure_events_table() -> bool:
    """Create bot_twin_events once (migration 041). True when the table exists."""
    global _events_table_ready
    if _events_table_ready:
        return True
    try:
        database_service.execute_query(
            """
            CREATE TABLE IF NOT EXISTS bot_twin_events (
                id BIGSERIAL PRIMARY KEY,
                at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                action TEXT NOT NULL,
                source_id TEXT NOT NULL,
                live_id TEXT,
                paper_id TEXT,
                details JSONB
            );
            CREATE INDEX IF NOT EXISTS bot_twin_events_live_idx ON bot_twin_events (live_id, at);
            CREATE INDEX IF NOT EXISTS bot_twin_events_paper_idx ON bot_twin_events (paper_id, at);
            """
        )
        _events_table_ready = True
    except Exception:
        logger.exception("Could not create bot_twin_events")
    return _events_table_ready


def twin_of(strat_instance_id: str, user_id: Optional[str] = None) -> Optional[str]:
    """The linked twin of a bot, else None. Call only when the column exists (ensure_twin_column). A failed read
    raises: a paired action must not quietly become a one-bot action."""
    if user_id is None:
        row = database_service.execute_query(
            "SELECT twin_id FROM strategy_instance WHERE strat_instance_id = %s",
            (strat_instance_id,),
            fetch_one=True,
        )
    else:
        row = database_service.execute_query(
            "SELECT twin_id FROM strategy_instance WHERE strat_instance_id = %s AND user_id = %s",
            (strat_instance_id, user_id),
            fetch_one=True,
        )
    return str(row["twin_id"]) if row and row.get("twin_id") else None


def pair_ids(strat_instance_id: str, user_id: Optional[str] = None, create: bool = True) -> List[str]:
    """The bot and its twin (when linked): the bots a paired action changes. With create=False (the worker) a
    missing column means no twin, and no DDL runs."""
    ready = ensure_twin_column() if create else twin_column_exists()
    twin = twin_of(strat_instance_id, user_id) if ready else None
    return [strat_instance_id, twin] if twin else [strat_instance_id]


def event_cte(
    action: str, source_id: str, ids: Sequence[str], details: Optional[dict] = None, changed: Optional[str] = None,
) -> tuple[str, tuple]:
    """A CTE that logs a paired action in the same statement (same NOW()) as the change of the bots ``ids``.

    Logs only when both bots of a pair are in ``ids`` and, with ``changed`` (the name of an earlier CTE), only
    when that CTE returns a row. Empty when the log table is missing: the change still goes
    through. Returns (sql, params); put the params where the sql goes in the statement."""
    if len(ids) != 2 or not ensure_events_table():
        return "", ()
    only_changed = f"\n                  AND EXISTS (SELECT 1 FROM {changed})" if changed else ""
    sql = f""", twin_event AS (
                INSERT INTO bot_twin_events (at, action, source_id, live_id, paper_id, details)
                SELECT NOW(), %s, %s,
                       MAX(si.strat_instance_id::text) FILTER (WHERE si.live_trading),
                       MAX(si.strat_instance_id::text) FILTER (WHERE NOT COALESCE(si.live_trading, FALSE)),
                       %s::jsonb
                FROM strategy_instance si
                WHERE si.strat_instance_id IN ({placeholders(ids)}){only_changed}
                HAVING COUNT(*) = 2
            )"""
    return sql, (action, source_id, json.dumps(details) if details is not None else None, *ids)


class TwinLinkError(ValueError):
    """A link that cannot be made; the message says why."""


def _mode(row: Dict[str, Any]) -> str:
    return "live" if row.get("live_trading") else "paper"


_RUN_COLUMNS = ("stop_loss", "start_dt", "expire_dt", "cutoff_interval", "price_increase", "trigger_decrease")


def _norm(value):
    """Numbers compare as numbers (Decimal 50.00000000 = 50), times and text as they are."""
    if value is None or hasattr(value, "isoformat") or isinstance(value, str):
        return value
    try:
        return float(value)
    except (TypeError, ValueError):
        return value


def _started(value) -> bool:
    """A start time in the past (or none) gates nothing any more: two such bots run the same windows."""
    if value is None:
        return True
    if not hasattr(value, "tzinfo"):
        return False
    now = datetime.now(timezone.utc) if value.tzinfo else datetime.utcnow()
    return value <= now


def _effective(row: Dict[str, Any]) -> Optional[dict]:
    """The settings a bot trades with: a key missing from an older snapshot takes its default, so an older bot and
    a newer one with the defaults written out compare equal."""
    params = parameters_for_row(row)
    strategy_id = parameter_strategy_id(row.get("strat_name"))
    if params is None or strategy_id is None:
        return params
    try:
        return normalize_parameters(strategy_id, params)
    except Exception:
        return params


def check_link(a: Dict[str, Any], b: Dict[str, Any]) -> None:
    """Raise TwinLinkError unless the two strategy_instance rows can be a linked pair."""
    if a["strat_instance_id"] == b["strat_instance_id"]:
        raise TwinLinkError("A bot cannot be its own twin")
    if bool(a.get("live_trading")) == bool(b.get("live_trading")):
        raise TwinLinkError(f"A twin pair needs one live bot and one paper bot; both are {_mode(a)}")
    if a.get("strat_name") != b.get("strat_name"):
        raise TwinLinkError(f"The bots use different templates: {a.get('strat_name')} and {b.get('strat_name')}")
    for row, other in ((a, b), (b, a)):
        if row.get("twin_id") and str(row["twin_id"]) != str(other["strat_instance_id"]):
            raise TwinLinkError(f"Bot {str(row['strat_instance_id'])[:8]} is linked to another twin; unlink it first")
    if int(a.get("is_active") or 0) != int(b.get("is_active") or 0):
        raise TwinLinkError("One bot runs and the other is paused; give both bots the same state first")
    # The run columns the monitor reads besides the settings: the time bounds and the stop loss.
    differ = [key for key in _RUN_COLUMNS if _norm(a.get(key)) != _norm(b.get(key))
              and not (key == "start_dt" and _started(a.get(key)) and _started(b.get(key)))]
    if differ:
        raise TwinLinkError("The bots are different: " + ", ".join(differ))
    pa, pb = _effective(a), _effective(b)
    if pa != pb:
        keys = sorted(k for k in set(pa or {}) | set(pb or {}) if (pa or {}).get(k) != (pb or {}).get(k))
        raise TwinLinkError("The settings are different: " + ", ".join(keys or ["settings"]))


_ROW_SQL = """
    SELECT strat_instance_id, user_id, strat_name, live_trading, is_active, twin_id, updown_parameters,
           low_bound, high_bound, monitor_interval, trigger_price, order_size_usdc,
           acceleration_horizon_seconds, min_acceleration_cents_per_s2,
           stop_loss, start_dt, expire_dt, cutoff_interval, price_increase, trigger_decrease
    FROM strategy_instance WHERE strat_instance_id = %s AND user_id = %s
"""


def link(user_id: str, bot_id: str, twin_id: str) -> None:
    """Link two bots of one user as twins. Raises LookupError (a bot is not found) or TwinLinkError."""
    if not ensure_twin_column():
        raise RuntimeError("Twins are not available yet")
    a = database_service.execute_query(_ROW_SQL, (bot_id, user_id), fetch_one=True)
    b = database_service.execute_query(_ROW_SQL, (twin_id, user_id), fetch_one=True)
    if not a or not b:
        raise LookupError("Bot not found")
    a, b = dict(a), dict(b)
    check_link(a, b)
    log_sql, log_params = event_cte("link", bot_id, [bot_id, twin_id], {"is_active": int(a.get("is_active") or 0)})
    # Lock both rows and check again in the same statement: a stop or another link between the check above and
    # this write must not leave a half link or a pair in different states.
    row = database_service.execute_query(
        f"""
        WITH locked AS (
            SELECT strat_instance_id, twin_id, is_active FROM strategy_instance
            WHERE strat_instance_id IN (%s, %s) AND user_id = %s
            ORDER BY strat_instance_id
            FOR UPDATE
        ), linked AS (
            UPDATE strategy_instance
            SET twin_id = CASE WHEN strat_instance_id = %s THEN %s ELSE %s END
            WHERE strat_instance_id IN (%s, %s) AND user_id = %s
              AND (SELECT COUNT(*) FROM locked WHERE twin_id IS NULL OR twin_id IN (%s, %s)) = 2
              AND (SELECT COUNT(DISTINCT is_active) FROM locked) = 1
            RETURNING strat_instance_id
        ){log_sql.replace("FROM strategy_instance si", "FROM strategy_instance si JOIN linked l ON l.strat_instance_id = si.strat_instance_id")}
        SELECT COUNT(*) AS n FROM linked
        """,
        (bot_id, twin_id, user_id, bot_id, twin_id, bot_id, bot_id, twin_id, user_id, bot_id, twin_id, *log_params),
        fetch_one=True,
    )
    if not row or int(row["n"]) != 2:
        raise TwinLinkError("A bot changed during the link; try again")


def unlink(user_id: str, bot_id: str) -> Optional[str]:
    """Remove the twin link of a bot (both sides). Returns the former twin, else None."""
    if not ensure_twin_column():
        return None
    twin = twin_of(bot_id, user_id)
    if not twin:
        return None
    log_sql, log_params = event_cte("unlink", bot_id, [bot_id, twin])
    database_service.execute_query(
        f"""
        WITH unlinked AS (
            UPDATE strategy_instance SET twin_id = NULL
            WHERE strat_instance_id IN (%s, %s) AND user_id = %s
            RETURNING strat_instance_id
        ){log_sql}
        SELECT COUNT(*) AS n FROM unlinked
        """,
        (bot_id, twin, user_id, *log_params),
        fetch_one=True,
    )
    return twin


def events(user_id: str, bot_id: str, limit: int = 200) -> List[Dict[str, Any]]:
    """The paired actions of a bot, newest first."""
    if not ensure_events_table():
        return []
    rows = database_service.execute_query(
        """
        SELECT e.id, e.at, e.action, e.source_id, e.live_id, e.paper_id, e.details
        FROM bot_twin_events e
        WHERE (e.live_id = %s OR e.paper_id = %s)
          AND EXISTS (SELECT 1 FROM strategy_instance si WHERE si.strat_instance_id = %s AND si.user_id = %s)
        ORDER BY e.at DESC, e.id DESC
        LIMIT %s
        """,
        (bot_id, bot_id, bot_id, user_id, int(limit)),
        fetch_all=True,
    )
    out = []
    for row in rows or []:
        item = dict(row)
        item["at"] = item["at"].isoformat() if item.get("at") else None
        out.append(item)
    return out


def placeholders(ids: Sequence[str]) -> str:
    return ", ".join(["%s"] * len(ids))
