-- A bot's own name, shown instead of its template's title when set. NULL = no name (the template title shows).
-- The API also adds this column on first use (bots_api._ensure_name_column).
-- ADD COLUMN with no default is a catalog-only change, so running bots are not blocked.

ALTER TABLE strategy_instance
    ADD COLUMN IF NOT EXISTS bot_name TEXT NULL;
