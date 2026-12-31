-- Strategy-lab entries (paper only) for the two maker rules of the top-traders-week study (Oct 6 to 12) that held
-- in both halves of the week, with the study's own parameters. Rules: _workers/services/strategies/lab/rules.py.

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
    ('btc_lab_spot10_5m', 300, 'Lab M6 10 s spot-move bid — BTC 5m',
     'Maker. While the 10 s Binance move is above 2.2 bp (the BTC 90th percentile), bids at the best bid of the side the move favours. From the open to 3 s before the end. One clip per side.'),
    ('btc_lab_spot10_15m', 900, 'Lab M6 10 s spot-move bid — BTC 15m',
     'Maker. While the 10 s Binance move is above 2.2 bp (the BTC 90th percentile), bids at the best bid of the side the move favours. From the open to 3 s before the end. One clip per side.'),
    ('btc_lab_fav90_15m', 900, 'Lab M7 90c+ bid in the last 60 s — BTC 15m',
     'Maker. From 60 s to 3 s before the end, bids at the best bid of the side bid at 90 to 99c. One clip per window.'),
    ('sol_lab_fav90_15m', 900, 'Lab M7 90c+ bid in the last 60 s — SOL 15m',
     'Maker. From 60 s to 3 s before the end, bids at the best bid of the side bid at 90 to 99c. One clip per window.'),
    ('xrp_lab_fav90_15m', 900, 'Lab M7 90c+ bid in the last 60 s — XRP 15m',
     'Maker. From 60 s to 3 s before the end, bids at the best bid of the side bid at 90 to 99c. One clip per window.')
) AS v(strat_name, monitor_interval, title, description)
WHERE NOT EXISTS (
    SELECT 1
    FROM strategy s
    WHERE s.user_id IS NULL
      AND s.strat_name = v.strat_name
);
