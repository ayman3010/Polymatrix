-- Pinned bots show first in the bot list. NULL = not pinned; the value is when the bot was pinned.
-- The API also adds this column on first use (bots_api._ensure_pin_column).
-- ADD COLUMN with no default is a catalog-only change, so running bots are not blocked.

ALTER TABLE strategy_instance
    ADD COLUMN IF NOT EXISTS pinned_at TIMESTAMPTZ NULL;
