-- The lab decision shipper also adds this column when it starts.
ALTER TABLE bot_decisions ADD COLUMN IF NOT EXISTS execution JSONB;
