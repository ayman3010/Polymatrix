-- Persist the one-time initial price-bounds decision for UpDown orders.

ALTER TABLE future_orders
ADD COLUMN IF NOT EXISTS initial_eligible BOOLEAN NULL;
