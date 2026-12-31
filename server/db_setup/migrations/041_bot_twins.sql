-- Linked twins: a live bot and its paper twin. Start, pause, a stop-loss stop and settings changes on one bot
-- apply to both in one statement (_services/bot_twins.py). twin_id is the other bot of the pair; NULL = no twin.
-- bot_twin_events has one row per paired action, with the one database time both bots got.
-- The API and the worker also add both on first use (bot_twins.ensure_twin_column / ensure_events_table).

ALTER TABLE strategy_instance
    ADD COLUMN IF NOT EXISTS twin_id TEXT NULL;

CREATE TABLE IF NOT EXISTS bot_twin_events (
    id BIGSERIAL PRIMARY KEY,
    at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    action TEXT NOT NULL,           -- link, unlink, start, pause, stop_loss, settings
    source_id TEXT NOT NULL,        -- the bot the action came from
    live_id TEXT,
    paper_id TEXT,
    details JSONB                   -- the new settings of a settings change
);
CREATE INDEX IF NOT EXISTS bot_twin_events_live_idx ON bot_twin_events (live_id, at);
CREATE INDEX IF NOT EXISTS bot_twin_events_paper_idx ON bot_twin_events (paper_id, at);
