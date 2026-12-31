-- Strategy-lab stale-ask twins (Oct 24): the same taker as btc_lab_staleask_5m (limit fair - 3c) with another limit,
-- to test the margin forward on the same events. Rules: _workers/services/strategies/lab/stale_ask.py (MARGINS);
-- descriptions for the bot page: shared/lab_rules.json. Each paper twin walks a book depth of its own.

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
    ('btc_lab_staleaskm2_5m', 300, 'Lab stale ask at fair minus 2c — BTC 5m',
     'Taker. Same as the stale ask after a Binance move (5c fair-value move within 1 s), with the limit at fair minus 2c.'),
    ('btc_lab_staleaskm1_5m', 300, 'Lab stale ask at fair minus 1c — BTC 5m',
     'Taker. Same as the stale ask after a Binance move (5c fair-value move within 1 s), with the limit at fair minus 1c.'),
    ('btc_lab_staleaskm0_5m', 300, 'Lab stale ask at fair — BTC 5m',
     'Taker. Same as the stale ask after a Binance move (5c fair-value move within 1 s), with the limit at fair.'),
    ('btc_lab_staleaskp2_5m', 300, 'Lab stale ask at fair plus 2c — BTC 5m',
     'Taker. Same as the stale ask after a Binance move (5c fair-value move within 1 s), with the limit at fair plus 2c.')
) AS v(strat_name, monitor_interval, title, description)
WHERE NOT EXISTS (
    SELECT 1
    FROM strategy s
    WHERE s.user_id IS NULL
      AND s.strat_name = v.strat_name
);
