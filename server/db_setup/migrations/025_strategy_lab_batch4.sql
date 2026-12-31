-- Strategy-lab batch 4 (paper only, Oct 16): two variants from the three-day ranking
-- (strategy-lab/ranking_2026-10-16.md, keep_retry_delete_2026-10-16.md). Rules: _workers/services/strategies/lab/rules.py;
-- descriptions for the bot page: shared/lab_rules.json. Each variant replaces the cheap bids of its base bot.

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
    ('btc_lab_spot10floor_5m', 300, 'Lab M23 10 s move bid, no bid under 10c — BTC 5m',
     'Maker. Same quotes as spot10: while a 10 s Binance move is above 2.2 bp, bids at the best bid of the side the move favours, but never under 10c. One clip per side. Twin of spot10.'),
    ('btc_lab_trailbid30_15m', 900, 'Lab M24 trailing-side bid at 30 to 45c — BTC 15m',
     'Maker. Bids at the best bid of the side whose bid is 30 to 45c, from minute 2 to minute 12. 10 s pull after a Binance move against it. One clip per window. Twin of trailbid.')
) AS v(strat_name, monitor_interval, title, description)
WHERE NOT EXISTS (
    SELECT 1
    FROM strategy s
    WHERE s.user_id IS NULL
      AND s.strat_name = v.strat_name
);
