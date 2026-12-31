-- BTC 5m cheap fair-value bid, paper bots (cheapfv, 2026-11-22). Rule: _workers/services/strategies/lab/cheap_bid.py
-- (a copy of wallet 0x9eb4's late cheap bids; backtesting/research/trader-9eb4/README.md). Insert only.

INSERT INTO strategy (
    strat_name,
    default_low_bound,
    default_high_bound,
    default_monitor_interval,
    default_cutoff_interval,
    default_price_increase,
    default_trigger_decrease,
    default_trigger_price,
    default_order_size_usdc,
    user_id,
    title,
    description
)
SELECT v.strat_name, 0, 1, 300, 0, 0, 0, NULL, 5, NULL, v.title,
       'Paper. From 180 s to 30 s before the end of each 5m window: one post-only bid on each token at a fixed cheap '
       'price (setting price_cents, default 1) while the TWAP fair value of the token is at least ratio (default 2) '
       'times the price and the price is under the ask; one ticket of order_size_usdc per token and window.'
FROM (VALUES
    ('btc_lab_cheapfv_5m', 'Lab cheap fair-value bid — BTC 5m')
) AS v(strat_name, title)
WHERE NOT EXISTS (
    SELECT 1
    FROM strategy s
    WHERE s.user_id IS NULL
      AND s.strat_name = v.strat_name
);
