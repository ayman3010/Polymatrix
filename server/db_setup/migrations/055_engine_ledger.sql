-- One trading engine, step 2 (docs/engine_plan.md): the ledger tables. CREATE only (additive); no running service
-- writes them yet. Each row is the last snapshot from the engine WAL; wal_seq orders the snapshots, and an upsert
-- keeps the row with the higher wal_seq (server/engine/ledger.py PgSink), so a WAL replay is idempotent.
-- Apply by hand on the box: psql -f server/db_setup/migrations/055_engine_ledger.sql

CREATE TABLE IF NOT EXISTS engine_order (
    order_key     TEXT PRIMARY KEY,          -- engine id of the order (uuid hex)
    bot_id        TEXT NOT NULL,             -- spec id (engine_bot.bot_id)
    stage_id      TEXT,                      -- <bot_id>:<n>:<spec version>
    mode          TEXT NOT NULL,             -- live | paper
    condition_id  TEXT NOT NULL,
    token_id      TEXT NOT NULL,
    outcome       TEXT,
    side          TEXT NOT NULL,             -- BUY | SELL
    price         NUMERIC NOT NULL,
    size          NUMERIC NOT NULL,          -- shares
    state         TEXT NOT NULL,             -- sending | open | partial | filled | canceling | canceled | rejected | expired
    clob_id       TEXT,                      -- CLOB order hash (paper: paper-<uuid>)
    size_matched  NUMERIC NOT NULL DEFAULT 0,-- cumulative size_matched of the order events
    reason        TEXT,
    created_t     DOUBLE PRECISION NOT NULL, -- unix seconds
    updated_t     DOUBLE PRECISION NOT NULL,
    wal_seq       BIGINT NOT NULL
);
CREATE INDEX IF NOT EXISTS engine_order_bot_idx ON engine_order (bot_id, created_t DESC);
CREATE INDEX IF NOT EXISTS engine_order_clob_idx ON engine_order (clob_id);

CREATE TABLE IF NOT EXISTS engine_fill (
    trade_id       TEXT NOT NULL,            -- CLOB trade id
    clob_order_id  TEXT NOT NULL,            -- our order hash: one trade on 2 of our orders = 2 rows
    order_key      TEXT,
    bot_id         TEXT,
    mode           TEXT,
    condition_id   TEXT,
    token_id       TEXT,
    outcome        TEXT,
    side           TEXT,                     -- our side
    liquidity      TEXT,                     -- maker | taker
    price          NUMERIC,
    size           NUMERIC,                  -- shares of the trade on our order
    status         TEXT,                     -- MATCHED | MINED | RETRYING | CONFIRMED | FAILED
    final          BOOLEAN NOT NULL DEFAULT FALSE,  -- CONFIRMED or FAILED
    reversed       BOOLEAN NOT NULL DEFAULT FALSE,  -- FAILED: the fill does not count
    tx_hash        TEXT,
    first_t        DOUBLE PRECISION,
    updated_t      DOUBLE PRECISION,
    wal_seq        BIGINT NOT NULL,
    PRIMARY KEY (trade_id, clob_order_id)
);
CREATE INDEX IF NOT EXISTS engine_fill_bot_idx ON engine_fill (bot_id, first_t DESC);

CREATE TABLE IF NOT EXISTS engine_settle (
    bot_id        TEXT NOT NULL,
    condition_id  TEXT NOT NULL,
    token_id      TEXT NOT NULL,
    mode          TEXT,
    outcome       TEXT,
    shares        NUMERIC,
    cost          NUMERIC,
    payout        NUMERIC,
    pnl           NUMERIC,
    source        TEXT,                      -- chain | gamma | book
    settled_t     DOUBLE PRECISION,
    wal_seq       BIGINT NOT NULL,
    PRIMARY KEY (bot_id, condition_id, token_id)
);
