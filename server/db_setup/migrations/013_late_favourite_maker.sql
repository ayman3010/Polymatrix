-- Global catalogue entry for the late-favourite maker (edge hunt F1 rule R_G) on BTC 5-minute markets.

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
SELECT
    'btc_late_favourite_maker_5m',
    0,
    1,
    60,
    0,
    0,
    0,
    NULL,
    5,
    NULL,
    'Late favourite maker — BTC 5m',
    'Rests a post-only bid on the favourite at its best bid in the last 15 seconds when that bid is 0.970 to 0.995 and the Chainlink TWAP lock is strong (z >= 3.5); cancels 3 seconds before the end and holds fills to resolution. Order size is the USDC per market, at least 5 shares.'
WHERE NOT EXISTS (
    SELECT 1
    FROM strategy
    WHERE user_id IS NULL
      AND strat_name = 'btc_late_favourite_maker_5m'
);
