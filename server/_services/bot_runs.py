"""When each bot was running, so the P&L chart can stop at a pause and dash the gap until the next start."""

import logging

from _core.database_service import database_service

logger = logging.getLogger(__name__)

_ready = False

_CREATE = """
CREATE TABLE IF NOT EXISTS bot_run (
    strat_instance_id VARCHAR(255) NOT NULL,
    started_at        TIMESTAMPTZ  NOT NULL,
    stopped_at        TIMESTAMPTZ  NULL,
    CONSTRAINT bot_run_pkey PRIMARY KEY (strat_instance_id, started_at),
    CONSTRAINT bot_run_stop_after_start CHECK (stopped_at IS NULL OR stopped_at >= started_at),
    CONSTRAINT fk_bot_run_strategy_instance FOREIGN KEY (strat_instance_id)
        REFERENCES strategy_instance (strat_instance_id) ON DELETE CASCADE
)
"""

# Bots with no recorded stretches yet. A running bot is one open stretch from creation.
# If it was paused and started again, activated_at is the new start and the last order
# written before that is the previous stop, so the chart can dash that one gap.
# A paused bot ends at the largest batch of inactive unfilled orders (the pause writes
# them together), else its last settlement, else its creation.
_BACKFILL_ACTIVE_OPEN = """
INSERT INTO bot_run (strat_instance_id, started_at, stopped_at)
SELECT si.strat_instance_id, si.create_dt AT TIME ZONE 'UTC', NULL
FROM strategy_instance si
WHERE si.is_active = 1
  AND NOT EXISTS (
      SELECT 1 FROM bot_run r WHERE r.strat_instance_id = si.strat_instance_id
  )
"""

_BACKFILL_ACTIVE = """
INSERT INTO bot_run (strat_instance_id, started_at, stopped_at)
SELECT si.strat_instance_id,
       si.create_dt AT TIME ZONE 'UTC',
       CASE
           WHEN si.activated_at IS NOT NULL
                AND si.activated_at > (si.create_dt AT TIME ZONE 'UTC') + INTERVAL '2 minutes'
                AND prev.last_at IS NOT NULL
                AND prev.last_at >= (si.create_dt AT TIME ZONE 'UTC')
                AND prev.last_at <= si.activated_at - INTERVAL '2 minutes'
           THEN prev.last_at
           ELSE NULL
       END
FROM strategy_instance si
LEFT JOIN LATERAL (
    SELECT MAX(fo.created_at) AT TIME ZONE 'UTC' AS last_at
    FROM future_orders fo
    WHERE fo.strat_id = si.strat_instance_id
      AND si.activated_at IS NOT NULL
      AND (fo.created_at AT TIME ZONE 'UTC') < si.activated_at
) prev ON TRUE
WHERE si.is_active = 1
  AND NOT EXISTS (
      SELECT 1 FROM bot_run r WHERE r.strat_instance_id = si.strat_instance_id
  )
"""

_BACKFILL_RESTART = """
INSERT INTO bot_run (strat_instance_id, started_at, stopped_at)
SELECT si.strat_instance_id, si.activated_at, NULL
FROM strategy_instance si
WHERE si.is_active = 1
  AND si.activated_at IS NOT NULL
  AND EXISTS (
      SELECT 1 FROM bot_run r
      WHERE r.strat_instance_id = si.strat_instance_id
        AND r.stopped_at IS NOT NULL
        AND r.started_at = si.create_dt AT TIME ZONE 'UTC'
        AND r.stopped_at < si.activated_at
  )
  AND NOT EXISTS (
      SELECT 1 FROM bot_run r
      WHERE r.strat_instance_id = si.strat_instance_id AND r.stopped_at IS NULL
  )
"""

_BACKFILL_PAUSED = """
INSERT INTO bot_run (strat_instance_id, started_at, stopped_at)
SELECT si.strat_instance_id,
       si.create_dt AT TIME ZONE 'UTC',
       LEAST(
           NOW(),
           GREATEST(
               si.create_dt AT TIME ZONE 'UTC',
               COALESCE(batch.stop_at, settle.last_at, si.create_dt AT TIME ZONE 'UTC')
           )
       )
FROM strategy_instance si
LEFT JOIN LATERAL (
    SELECT (fo.updated_at AT TIME ZONE 'UTC') AS stop_at
    FROM future_orders fo
    WHERE fo.strat_id = si.strat_instance_id
      AND fo.is_active = 0
      AND fo.status <> 'filled'
    GROUP BY fo.updated_at
    ORDER BY COUNT(*) DESC, fo.updated_at DESC
    LIMIT 1
) batch ON TRUE
LEFT JOIN LATERAL (
    SELECT MAX(fo.settled_at) AS last_at
    FROM future_orders fo
    WHERE fo.strat_id = si.strat_instance_id
) settle ON TRUE
WHERE COALESCE(si.is_active, 0) <> 1
  AND NOT EXISTS (
      SELECT 1 FROM bot_run r WHERE r.strat_instance_id = si.strat_instance_id
  )
"""


def ensure_bot_runs(execute=None) -> bool:
    """Create bot_run and fill one stretch per bot that has none. True when the table is usable."""
    global _ready
    if _ready:
        return True
    execute = execute or database_service.execute_query
    try:
        row = execute(
            """
            SELECT 1 FROM information_schema.tables
            WHERE table_schema = 'public' AND table_name = 'bot_run'
            """,
            fetch_one=True,
        )
        if not row:
            execute(_CREATE)
        activated = execute(
            """
            SELECT 1 FROM information_schema.columns
            WHERE table_schema = 'public' AND table_name = 'strategy_instance' AND column_name = 'activated_at'
            """,
            fetch_one=True,
        )
        if activated:
            execute(_BACKFILL_ACTIVE)
            execute(_BACKFILL_RESTART)
        else:
            execute(_BACKFILL_ACTIVE_OPEN)
        execute(_BACKFILL_PAUSED)
    except Exception:
        logger.exception("Could not prepare bot run history")
        return False
    _ready = True
    return True


def open_bot_run(strat_instance_id: str, execute=None) -> None:
    """Open a stretch. A stretch that is already open is left as it is."""
    execute = execute or database_service.execute_query
    if not ensure_bot_runs(execute):
        return
    execute(
        """
        INSERT INTO bot_run (strat_instance_id, started_at)
        SELECT %s, NOW()
        WHERE NOT EXISTS (
            SELECT 1 FROM bot_run
            WHERE strat_instance_id = %s AND stopped_at IS NULL
        )
        """,
        (strat_instance_id, strat_instance_id),
    )


def close_bot_run(strat_instance_id: str, execute=None) -> None:
    """End the open stretch at the current time."""
    execute = execute or database_service.execute_query
    if not ensure_bot_runs(execute):
        return
    execute(
        """
        UPDATE bot_run
        SET stopped_at = NOW()
        WHERE strat_instance_id = %s AND stopped_at IS NULL
        """,
        (strat_instance_id,),
    )


def bot_runs(strat_instance_id: str, execute=None):
    """Stretches in start order: started_at, stopped_at (null while running)."""
    execute = execute or database_service.execute_query
    if not ensure_bot_runs(execute):
        return []
    return execute(
        """
        SELECT started_at, stopped_at
        FROM bot_run
        WHERE strat_instance_id = %s
        ORDER BY started_at
        """,
        (strat_instance_id,),
        fetch_all=True,
    ) or []
