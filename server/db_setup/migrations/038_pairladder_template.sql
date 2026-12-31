-- Pair ladder on BTC 5m (paper only, Oct 27): strategy-lab/mechanism_fair_pair_ladder.md, from wallet 0x764f
-- (research/trader-764f). Rule: _workers/services/strategies/lab/rules.py (_pairladder). Apply by hand on the box.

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
    ('btc_lab_pairladder_5m', 300, 'Lab pair ladder — BTC 5m',
     'Maker. 5-share bids on both sides at the best bid, never above fair minus 1.5c, 20c to 95c. Up to 4 fills '
     'per side, at most 10 unpaired shares, no bid while the 10 s Binance move against a side is 5 bp or more.')
) AS v(strat_name, monitor_interval, title, description)
WHERE NOT EXISTS (
    SELECT 1
    FROM strategy s
    WHERE s.user_id IS NULL
      AND s.strat_name = v.strat_name
);
