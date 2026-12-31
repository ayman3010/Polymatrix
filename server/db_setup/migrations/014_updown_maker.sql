-- Global catalogue entry for the two-sided Up/Down maker on BTC 15-minute markets (paper only for now).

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
    'btc_updown_maker_15m',
    0,
    1,
    900,
    0,
    0,
    0,
    NULL,
    5,
    NULL,
    'Up/Down maker — BTC 15m',
    'Rests post-only bids on both Up and Down from 20 s after the open until 5 minutes before the end, half a tick behind the microprice, while the mid is 0.20 to 0.80 and the spread is at most 2c. Pulls a side for 5 s after a 3 bp Binance move against it, and keeps at most one clip unpaired. Filled pairs pay $1 at resolution; every fill earns the maker rebate. Order size is the USDC per clip, at least 5 shares. Paper trading only.'
WHERE NOT EXISTS (
    SELECT 1
    FROM strategy
    WHERE user_id IS NULL
      AND strat_name = 'btc_updown_maker_15m'
);
