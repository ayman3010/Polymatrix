-- Scorecard tab of the Bots page: one row per live bot (app bot or probe) and US Eastern day.
-- deploy/box/scorecard_job.py fills it each 15 min (today and the 7 days before). CREATE / ADD COLUMN only.
-- Apply by hand on the box: psql -f server/db_setup/migrations/054_bot_scorecard.sql

ALTER TABLE probe_order ADD COLUMN IF NOT EXISTS rebate NUMERIC;   -- estimated maker rebate of the order's fills

CREATE TABLE IF NOT EXISTS bot_scorecard (
    bot_key          TEXT        NOT NULL,   -- strat_instance_id of an app bot, probe name, or _wallet / _other
    day              DATE        NOT NULL,   -- US Eastern day
    kind             TEXT        NOT NULL,   -- app | probe | wallet | other
    name             TEXT        NOT NULL,
    fills            INTEGER     NOT NULL DEFAULT 0,
    staked           NUMERIC,                -- USD cost of the fills of the day
    settled_pnl      NUMERIC,                -- P&L of the fills that settled on the day
    rebate           NUMERIC,                -- rebates of the fills of the day (app: rebate_usdc; probe: estimate)
    open_cost        NUMERIC,                -- open fills at the last run of the day: cost
    open_value       NUMERIC,                -- ... and value at the market price (data-api positions)
    markout_mean     NUMERIC,                -- evidence check (control 3): mean markout per USD, all fills to now
    markout_se       NUMERIC,
    markout_n        INTEGER,
    markout_horizon  TEXT,
    fills_today      INTEGER,                -- day cap (control 4): fills of the day and the cap
    day_cap          INTEGER,
    paused           BOOLEAN,
    pause_reason     TEXT,
    wallet_staked    NUMERIC,                -- wallet BUY USDC of the bot's markets on the day (data-api v2 activity)
    wallet_pnl       NUMERIC,                -- wallet P&L of the markets that the bot settled on the day (positions)
    gap_staked       NUMERIC,
    gap_pnl          NUMERIC,
    flag             TEXT,                   -- gap above 0.50 USD, or a market shared with another bot
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (bot_key, day)
);

CREATE INDEX IF NOT EXISTS bot_scorecard_day_idx ON bot_scorecard (day DESC);
