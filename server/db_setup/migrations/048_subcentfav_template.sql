-- Sub-cent favourite bid on BTC 5m (live probe, Nov 13): strategy-lab/mechanism_subcent_favourite.md, rule v1 frozen in
-- commit f667db3c. Rule: _workers/services/strategies/lab/rules.py `_subcentfav`. Insert only.
-- Apply by hand on the box (deploy/box/create_subcentfav_bots.py applies it too).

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
    ('btc_lab_subcentfav_5m', 300, 'Lab sub-cent favourite bid — BTC 5m',
     'Maker. At 60, 30 and 10 s before the end, one 5-share bid 0.1c over a favourite best bid of 99c or more '
     '(the tick is 0.1c there), held to settlement. One bid per window.')
) AS v(strat_name, monitor_interval, title, description)
WHERE NOT EXISTS (
    SELECT 1
    FROM strategy s
    WHERE s.user_id IS NULL
      AND s.strat_name = v.strat_name
);
