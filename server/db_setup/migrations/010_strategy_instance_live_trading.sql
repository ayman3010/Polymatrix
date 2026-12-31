-- Existing bots stay live. New rows that omit the flag are paper.

ALTER TABLE strategy_instance
    ADD COLUMN IF NOT EXISTS live_trading BOOLEAN NOT NULL DEFAULT TRUE;

ALTER TABLE strategy_instance
    ALTER COLUMN live_trading SET DEFAULT FALSE;
