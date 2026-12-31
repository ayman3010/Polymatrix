-- Stale-ask decisions of the lab bots, copied from the box log by deploy/box/decision_shipper.py
-- (trades and misses on the Analysis tab of the Bots page). The shipper also creates the table.
CREATE TABLE IF NOT EXISTS bot_decisions (
    row_id TEXT NOT NULL,
    decision_ms DOUBLE PRECISION NOT NULL,
    side TEXT NOT NULL,
    strat_id VARCHAR(255) NOT NULL,
    decided_at TIMESTAMPTZ NOT NULL,
    market_slug TEXT,
    mode TEXT,
    status TEXT,
    outcome TEXT,
    fair REAL,
    limit_price REAL,
    ask REAL,
    seconds_left REAL,
    l_ms REAL,
    hold_ms REAL,
    ask_age_ms REAL,
    book_events INTEGER,
    stake_usdc REAL,
    fill_shares REAL,
    fill_spent REAL,
    sim_shares REAL,
    sim_avg_price REAL,
    PRIMARY KEY (row_id, decision_ms, side)
);
CREATE INDEX IF NOT EXISTS idx_bot_decisions_strat ON bot_decisions (strat_id, decided_at DESC);
-- Tables made before the foreign key: drop the rows of deleted bots, then add the key.
DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'fk_bot_decisions_strategy_instance') THEN
        DELETE FROM bot_decisions d
        WHERE NOT EXISTS (SELECT 1 FROM strategy_instance s WHERE s.strat_instance_id = d.strat_id);
        ALTER TABLE bot_decisions ADD CONSTRAINT fk_bot_decisions_strategy_instance FOREIGN KEY (strat_id)
            REFERENCES strategy_instance (strat_instance_id) ON DELETE CASCADE;
    END IF;
END $$;
