-- Strategy-lab entry (paper only): the BTC 1h fair-value maker traded as round trips (longer-timeframes thread,
-- Oct 13). Rules: _workers/services/strategies/lab/rules.py.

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
    ('btc_lab_hourpair_1h', 3600, 'Lab M9 round-trip fair-value maker — BTC 1h',
     'Maker. Bids both sides 2c under the Binance fair value, one clip per side. After one side fills, the other side bids up to 1c under fair (pair cost at most 99c). 15 min before the end, an unpaired side is closed by buying the other side at the ask.')
) AS v(strat_name, monitor_interval, title, description)
WHERE NOT EXISTS (
    SELECT 1
    FROM strategy s
    WHERE s.user_id IS NULL
      AND s.strat_name = v.strat_name
);
