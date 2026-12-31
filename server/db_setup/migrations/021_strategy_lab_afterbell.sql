-- Strategy-lab after-the-end winner bid (paper only, Oct 14): research/other-pathways in the project files.
-- Rule: _workers/services/strategies/lab/rules.py (afterbell); description for the bot page: shared/lab_rules.json.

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
    ('btc_lab_afterbell_5m', 300, 'Lab M18 after-the-end winner bid — BTC 5m',
     'Maker. After the end, when the official end TWAP and all 60 spot reports name the same winner, one clip at 99c on the winner from 10 s to 55 s after the end. Held to resolution.'),
    ('btc_lab_afterbell_15m', 900, 'Lab M18 after-the-end winner bid — BTC 15m',
     'Maker. After the end, when the official end TWAP and all 60 spot reports name the same winner, one clip at 99c on the winner from 10 s to 55 s after the end. Held to resolution.'),
    ('eth_lab_afterbell_5m', 300, 'Lab M18 after-the-end winner bid — ETH 5m',
     'Maker. After the end, when the official end TWAP and all 60 spot reports name the same winner, one clip at 99c on the winner from 10 s to 55 s after the end. Held to resolution.')
) AS v(strat_name, monitor_interval, title, description)
WHERE NOT EXISTS (
    SELECT 1
    FROM strategy s
    WHERE s.user_id IS NULL
      AND s.strat_name = v.strat_name
);
