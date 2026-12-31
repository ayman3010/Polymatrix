-- Strategy-lab stale-ask taker (paper only, Oct 14): buys the asks that a 5c Binance-driven fair-value move left
-- behind, and logs the reaction delay of every decision. Rule: _workers/services/strategies/lab/stale_ask.py
-- (event driven from the Binance feed); description for the bot page: shared/lab_rules.json.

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
    ('btc_lab_staleask_5m', 300, 'Lab stale ask after a Binance move — BTC 5m',
     'Taker. When a Binance move lifts the TWAP fair value of a side by 5c or more within 1 s, buys the asks of that side at fair minus 3c or lower, 162 ms after the decision, up to the clip. One buy per side and window. Logs the reaction delay of every decision.')
) AS v(strat_name, monitor_interval, title, description)
WHERE NOT EXISTS (
    SELECT 1
    FROM strategy s
    WHERE s.user_id IS NULL
      AND s.strat_name = v.strat_name
);
