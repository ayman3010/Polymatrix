-- Strategy-lab batch 3 (paper only, Oct 14): variants from the one-day ranking of the lab
-- (strategy-lab/ranking_2026-10-14.md). Rules: _workers/services/strategies/lab/rules.py; descriptions for the
-- bot page: shared/lab_rules.json. Each variant runs beside its base bot.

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
    ('btc_lab_spot10fav_5m', 300, 'Lab M18 10 s move bid, favourite only — BTC 5m',
     'Maker. While a 10 s Binance move is above 2.2 bp, bids at the best bid of the side the move favours, only while that bid is 55c or more. One clip per side. Twin of spot10.'),
    ('btc_lab_microfav_5m', 300, 'Lab M19 microprice bid, favourite only — BTC 5m',
     'Maker. Quotes one tick under the microprice, never above the best bid, only on the side whose microprice is 55c or more. 10 s pull after a Binance move against it. Twin of microbid.'),
    ('btc_lab_microfav_15m', 900, 'Lab M19 microprice bid, favourite only — BTC 15m',
     'Maker. Quotes one tick under the microprice, never above the best bid, only on the side whose microprice is 55c or more. 10 s pull after a Binance move against it. Twin of microbid.'),
    ('btc_lab_reversebid_5m', 300, 'Lab M20 reverse as a maker — BTC 5m',
     'Maker. From 5 s to 60 s after the open, bids at the best bid of the side that lost the previous window, while that bid is 30 to 70c. One clip. 10 s pull after a Binance move against it. Maker twin of reverse.'),
    ('btc_lab_spot10sig_5m', 300, 'Lab M21 10 s move bid with a signal scratch — BTC 5m',
     'Maker. Same quotes as spot10. A filled leg 3c or more under water is closed by a taker buy of the other side only while a 10 s Binance move above 2.2 bp goes against the leg. Twin of spot10 and spot10scratch.'),
    ('btc_lab_deepsig_15m', 900, 'Lab M22 two-sided ladder with a signal scratch — BTC 15m',
     'Maker. Same quotes as deepmaker. A filled leg 3c or more under water is closed by a taker buy of the other side only while a 10 s Binance move above 2.2 bp goes against the leg. Twin of deepmaker and deepscratch.')
) AS v(strat_name, monitor_interval, title, description)
WHERE NOT EXISTS (
    SELECT 1
    FROM strategy s
    WHERE s.user_id IS NULL
      AND s.strat_name = v.strat_name
);
