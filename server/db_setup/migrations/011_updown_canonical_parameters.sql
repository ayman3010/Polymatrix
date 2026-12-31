-- Canonical backtesting-compatible settings for new live UpDown orders.
-- Existing rows remain NULL and continue using their legacy runtime fields.

ALTER TABLE strategy_instance
    ADD COLUMN IF NOT EXISTS updown_parameters JSONB NULL;

ALTER TABLE future_orders
    ADD COLUMN IF NOT EXISTS updown_parameters JSONB NULL;
