-- Protected maker on BTC 5m (paper only, Oct 27): strategy-lab/mechanism_protected_maker.md. Rule:
-- _workers/services/strategies/lab/rules.py (_protmaker, protmaker_pull); the pull on each Binance update:
-- LabStrategy._maker_spot_event. Apply by hand on the box.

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
    ('btc_lab_protmaker_5m', 300, 'Lab protected maker — BTC 5m',
     'Maker. 5-share bids on both sides at the best bid, never above fair minus 2c, 10c to 90c. Each Binance '
     'update pulls a bid at once when the 1 s move is 2 bp against it or its fair falls 1c. One fill per side.')
) AS v(strat_name, monitor_interval, title, description)
WHERE NOT EXISTS (
    SELECT 1
    FROM strategy s
    WHERE s.user_id IS NULL
      AND s.strat_name = v.strat_name
);
