-- One trading engine, step 4 (docs/engine_plan.md): the bot registry (read model) and the pause set. CREATE only
-- (additive). A remove from the pause set is an UPDATE (active = false), never a DELETE; a bot that is gone keeps its
-- row with present = false.
-- Apply by hand on the box: psql -f server/db_setup/migrations/056_engine_registry.sql

CREATE TABLE IF NOT EXISTS engine_bot (
    bot_id       TEXT PRIMARY KEY,           -- app:<strat_instance_id> | probe:<root folder name>
    kind         TEXT NOT NULL,              -- app | probe
    name         TEXT,
    live         BOOLEAN NOT NULL,
    root         TEXT,                       -- probe folder (one KILL file per root)
    units        TEXT,                       -- probe units with this root, comma separated
    stop_usd     NUMERIC,
    day_cap      INTEGER,
    stage_usd    NUMERIC,
    twin_id      TEXT,
    settings     JSONB,                      -- the imported flags / settings
    old_running  BOOLEAN,                    -- the old system: is_active = 1, or an active unit and no KILL file
    kill_marker  TEXT,                       -- the 'by' of the KILL file of the root, when there is one
    present      BOOLEAN NOT NULL DEFAULT TRUE,
    spec         JSONB,                      -- the engine spec (filled at the cutover of the bot, step 7 and later)
    spec_version TEXT,
    seen_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS engine_pause (
    bot_id      TEXT NOT NULL,
    reason      TEXT NOT NULL,               -- = the writer name: account_guard | trail | evidence | owner | ...
    writer      TEXT NOT NULL,
    active      BOOLEAN NOT NULL DEFAULT TRUE,
    detail      JSONB,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (bot_id, reason)
);

CREATE TABLE IF NOT EXISTS engine_pause_log (
    id          BIGSERIAL PRIMARY KEY,
    t           TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    bot_id      TEXT NOT NULL,
    reason      TEXT NOT NULL,
    writer      TEXT NOT NULL,
    action      TEXT NOT NULL,               -- add | remove
    detail      JSONB
);
CREATE INDEX IF NOT EXISTS engine_pause_log_bot_idx ON engine_pause_log (bot_id, t DESC);
