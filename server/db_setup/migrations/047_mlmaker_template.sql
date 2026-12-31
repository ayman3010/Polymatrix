-- ML maker quote filter on BTC 5m (paper only, Nov 1): strategy-lab/mechanism_ml_maker_protect.md. Rule:
-- _workers/services/strategies/lab/ml_maker.py with the frozen model mlmaker_v1 (frozen in commit 71262b90).
-- Apply by hand on the box (deploy/box/create_mlmaker_bot.py applies it too).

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
    ('btc_lab_mlmaker_5m', 300, 'Lab ML maker filter — BTC 5m',
     'Maker. Each second, a 5-share bid at the best bid of each token for 1 s, posted only when the frozen '
     'LightGBM model mlmaker_v1 forecasts a positive quote value (fill chance x 5 s markout + rebate).')
) AS v(strat_name, monitor_interval, title, description)
WHERE NOT EXISTS (
    SELECT 1
    FROM strategy s
    WHERE s.user_id IS NULL
      AND s.strat_name = v.strat_name
);
