-- Store the paper taker fee and maker rebate on each fill, so bot P&L can show them apart,
-- and whether the fill was a maker (resting order) or a taker fill.
-- making_amount already includes both; these columns only make them explicit.
-- Live fills leave fee_usdc and rebate_usdc NULL: the exchange reports no per-fill fee here,
-- and pays rebates daily. The engine still sets liquidity on new live fills.
--
-- Run this before deploying the code that writes the columns. ADD COLUMN with no default
-- is a catalog-only change, so running bots are not blocked.

ALTER TABLE future_orders
    ADD COLUMN IF NOT EXISTS fee_usdc NUMERIC(15,6) NULL,
    ADD COLUMN IF NOT EXISTS rebate_usdc NUMERIC(15,6) NULL,
    ADD COLUMN IF NOT EXISTS liquidity VARCHAR(5) NULL;

-- Backfill paper fills from the stored amounts: triggered_price is the pre-fee VWAP, so
-- making_amount - taking_amount * triggered_price is the fee (> 0) or the rebate (< 0).
-- Checked against the engine logs on 2026-10-13: exact from 02:52 UTC; 33 earlier taker rows
-- stored 2-decimal amounts and are off by at most 0.0075 each. Rows without triggered_at
-- predate the fee and are left alone (an update would move their updated_at).
-- Live fills (non-paper order ids) stay NULL.
UPDATE future_orders
SET fee_usdc = GREATEST(making_amount - taking_amount * triggered_price, 0),
    rebate_usdc = GREATEST(taking_amount * triggered_price - making_amount, 0),
    -- Taker fills store 'paper-<id>'; resting (maker) fills store 'paper-<id>-<seq>'.
    liquidity = CASE WHEN order_id = 'paper-' || id THEN 'taker' ELSE 'maker' END
WHERE status = 'filled'
  AND order_id LIKE 'paper-%'
  AND triggered_at IS NOT NULL
  AND triggered_price > 0 AND taking_amount > 0 AND making_amount IS NOT NULL
  AND fee_usdc IS NULL AND rebate_usdc IS NULL;
