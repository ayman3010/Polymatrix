-- Archived bots are hidden in the bot list until the user shows the Archived group.
-- NULL = not archived; the value is when the bot was archived. Archiving does not pause a bot.
-- The API also adds this column on first use (bots_api._ensure_archive_column).
-- ADD COLUMN with no default is a catalog-only change, so running bots are not blocked.

ALTER TABLE strategy_instance
    ADD COLUMN IF NOT EXISTS archived_at TIMESTAMPTZ NULL;
