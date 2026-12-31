-- Probes tab of the Bots page: the standalone live probes on the box (systemd units, not app bots).
-- deploy/box/probe_sync.py fills these tables from the probe files each 60 s. The bot worker never reads them.
-- CREATE only. Apply by hand on the box: psql -f server/db_setup/migrations/053_probe_tables.sql

CREATE TABLE IF NOT EXISTS probe_state (
    name           TEXT        NOT NULL,             -- probe key, for example esports-maker
    mode           TEXT        NOT NULL,             -- live | dry-run
    label          TEXT        NOT NULL,
    family         TEXT        NOT NULL,             -- maker | release | reward | hitsnipe
    twin           TEXT,                             -- mode of the twin row of the same probe (dry-run for a live row)
    unit           TEXT        NOT NULL,             -- systemd unit pattern
    unit_state     TEXT        NOT NULL,             -- active | inactive | failed | ...
    units_active   INTEGER     NOT NULL DEFAULT 0,
    units_total    INTEGER     NOT NULL DEFAULT 0,
    orders         INTEGER     NOT NULL DEFAULT 0,
    fills          INTEGER     NOT NULL DEFAULT 0,
    open_bids      INTEGER     NOT NULL DEFAULT 0,
    open_usd       NUMERIC,
    held_usd       NUMERIC,
    lost_usd       NUMERIC,
    won_usd        NUMERIC,
    settled_pnl    NUMERIC,
    stop_usd       NUMERIC,
    budget_left    NUMERIC,
    stopped        TEXT,
    last_log_at    TIMESTAMPTZ,
    updated_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (name, mode)
);

CREATE TABLE IF NOT EXISTS probe_order (
    name           TEXT        NOT NULL,
    mode           TEXT        NOT NULL,
    order_id       TEXT        NOT NULL,
    posted_at      TIMESTAMPTZ NOT NULL,
    slug           TEXT,
    market         TEXT,
    cid            TEXT,
    token          TEXT,
    outcome        TEXT,
    price          NUMERIC,
    shares         NUMERIC,
    usd            NUMERIC,
    status         TEXT        NOT NULL,             -- filled | missed | open
    end_reason     TEXT,                             -- cancel reason, expired, no_match, ...
    filled_at      TIMESTAMPTZ,
    fill_shares    NUMERIC,
    cost           NUMERIC,
    payout         NUMERIC,                          -- payout per share at settlement (1, 0 or 0.5)
    pnl            NUMERIC,                          -- filled: shares x payout - cost; missed: would-be P&L of the full size
    settled_at     TIMESTAMPTZ,
    updated_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (name, mode, order_id)
);

CREATE INDEX IF NOT EXISTS probe_order_time_idx ON probe_order (name, mode, posted_at DESC);
