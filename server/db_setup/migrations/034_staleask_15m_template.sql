-- Stale-ask taker on BTC 15m (Oct 25): the same rule as 5m on the 15m up/down markets (exchange taker delay on,
-- like 5m). The window is open the whole 15 minutes (monitor interval 900 s). Apply by hand on the box.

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
    ('btc_lab_staleask_15m', 900, 'Lab stale ask after a Binance move — BTC 15m',
     'Taker. After a Binance move (5c fair-value move within 1 s), buys the asks at fair minus the bot''s margin '
     '(default 3c) or lower.')
) AS v(strat_name, monitor_interval, title, description)
WHERE NOT EXISTS (
    SELECT 1
    FROM strategy s
    WHERE s.user_id IS NULL
      AND s.strat_name = v.strat_name
);
