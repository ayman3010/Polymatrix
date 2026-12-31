-- Strategy-lab entries (paper only) for BTC hourly Up/Down markets (longer-timeframes thread, Oct 13).
-- Hourly markets settle on the Binance 1h candle. Rules: _workers/services/strategies/lab/rules.py.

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
SELECT v.strat_name, 0, 1, v.monitor_interval, 0, 0, 0, NULL, 5, NULL, v.title, v.description
FROM (VALUES
    ('btc_lab_hourmaker_1h', 3600, 'Lab M8 Binance fair-value maker — BTC 1h',
     'Maker. From 1 min after the open to 15 min before the end, bids on both sides 2c under the Binance fair value (candle close >= open), never above the best bid. Pulls a side for 10 s after a 10 s Binance move above 2.2 bp against it. At most one open clip, 4 clips per side.'),
    ('btc_lab_prewindow_1h', 3900, 'Lab M1 pre-window bids — BTC 1h',
     'Maker. In the 5 min before the open, bids on both sides 2c under the mid while the book is tight and undecided. One clip per side.')
) AS v(strat_name, monitor_interval, title, description)
WHERE NOT EXISTS (
    SELECT 1
    FROM strategy s
    WHERE s.user_id IS NULL
      AND s.strat_name = v.strat_name
);
