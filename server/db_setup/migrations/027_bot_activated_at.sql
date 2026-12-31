-- When the current run started. NULL while the bot is paused.
-- The API also adds this column on first use (bots_api._ensure_activated_column)
-- and fills it from create_dt for bots that are already running.
-- ADD COLUMN with no default is a catalog-only change, so running bots are not blocked.

ALTER TABLE strategy_instance
    ADD COLUMN IF NOT EXISTS activated_at TIMESTAMPTZ NULL;

UPDATE strategy_instance
SET activated_at = create_dt AT TIME ZONE 'UTC'
WHERE is_active = 1 AND activated_at IS NULL;
