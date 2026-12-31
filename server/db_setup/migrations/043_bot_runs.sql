-- One row per stretch a bot was running. stopped_at is null while that stretch is still open.
-- The P&L chart ends a paused bot at the last stop, and draws a dashed line across each gap.
-- The API also creates this table on first use (server/_services/bot_runs.py).

CREATE TABLE IF NOT EXISTS bot_run (
    strat_instance_id VARCHAR(255) NOT NULL,
    started_at        TIMESTAMPTZ  NOT NULL,
    stopped_at        TIMESTAMPTZ  NULL,
    CONSTRAINT bot_run_pkey PRIMARY KEY (strat_instance_id, started_at),
    CONSTRAINT bot_run_stop_after_start CHECK (stopped_at IS NULL OR stopped_at >= started_at),
    CONSTRAINT fk_bot_run_strategy_instance FOREIGN KEY (strat_instance_id)
        REFERENCES strategy_instance (strat_instance_id) ON DELETE CASCADE
);
