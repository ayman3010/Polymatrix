-- Strategy-lab batch 2 (paper only, Oct 13): the rules from the "New strategy ideas" file merged with the
-- "Paper test many strategies" list. Rules: _workers/services/strategies/lab/rules.py; descriptions for the
-- bot page: shared/lab_rules.json.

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
    ('btc_lab_trailing_15m', 900, 'Lab T10 trailing side 30-45c — BTC 15m',
     'Taker. Buys the side asked at 30 to 45c (the trailing side), once per window, from minute 2 to minute 12.'),
    ('btc_lab_trailing_5m', 300, 'Lab T10 trailing side 30-45c — BTC 5m',
     'Taker. Buys the side asked at 30 to 45c (the trailing side), once per window, from 40 s to 240 s.'),
    ('btc_lab_hourend_1h', 3600, 'Lab T11 hourly end game — BTC 1h',
     'Taker. In the last 10 s of the hour, buys the side whose Binance fair value (close vs open) is 1c or more above its ask plus the fee. Skips weekends and 00:00 to 06:00 UTC.'),
    ('btc_lab_lastprint_5m', 300, 'Lab T12 final print — BTC 5m',
     'Taker. In the last 3 s, when the TWAP fair value with the Binance lead is 99.5c or more, buys that side at any ask up to 99.5c that pays the fee.'),
    ('btc_lab_lastprint_15m', 900, 'Lab T12 final print — BTC 15m',
     'Taker. In the last 3 s, when the TWAP fair value with the Binance lead is 99.5c or more, buys that side at any ask up to 99.5c that pays the fee.'),
    ('btc_lab_nested_15m', 900, 'Lab T13 nested 5m bound — BTC 15m',
     'Taker. In the last 5 min, buys the 15m side that the 5m market (same end TWAP) bids at least 1c plus the fee above the 15m ask: a bound between the two strikes.'),
    ('btc_lab_trailbid_15m', 900, 'Lab M10 trailing-side bid 10-45c — BTC 15m',
     'Maker. One clip at the best bid of the side bid at 10 to 45c, from minute 2 to minute 12; pulled for 10 s after a 10 s Binance move above 2.2 bp against it.'),
    ('eth_lab_btclead_5m', 300, 'Lab M11 alt bid on a BTC move — ETH 5m',
     'Maker. While a 10 s BTC move is above 2.2 bp and the ETH move is still below its median, bids at the ETH best bid on the side the BTC move favours. One clip per side.'),
    ('sol_lab_btclead_5m', 300, 'Lab M11 alt bid on a BTC move — SOL 5m',
     'Maker. While a 10 s BTC move is above 2.2 bp and the SOL move is still below its median, bids at the SOL best bid on the side the BTC move favours. One clip per side.'),
    ('btc_lab_hourfav_1h', 3600, 'Lab M12 hourly 90c+ favourite bid — BTC 1h',
     'Maker. One clip at the best bid of the side bid at 90 to 99c, 60 s to 3 s before the end of the hour. Skips weekends and 00:00 to 06:00 UTC.'),
    ('btc_lab_deepscratch_15m', 900, 'Lab M13 two-sided ladder with a scratch — BTC 15m',
     'Maker. The two-sided ladder (M2) plus a scratch: a filled leg 3c or more under water at the bid is closed by buying the other side at the ask; no more quotes in that window.'),
    ('btc_lab_spot10scratch_5m', 300, 'Lab M14 10 s spot-move bid with a scratch — BTC 5m',
     'Maker. The 10 s spot-move bid (M6) plus a scratch: a filled leg 3c or more under water at the bid is closed by buying the other side at the ask; no more quotes in that window.'),
    ('btc_lab_spotbidscratch_5m', 300, 'Lab M15 spot-move bid with a scratch — BTC 5m',
     'Maker. The spot-move bid (M3) plus a scratch: a filled leg 3c or more under water at the bid is closed by buying the other side at the ask; no more quotes in that window.'),
    ('btc_lab_nestbid_15m', 900, 'Lab M16 bid under the 5m-implied fair value — BTC 15m',
     'Maker. In the last 5 min, both sides 2c under the 15m fair value implied by the 5m market mid and the strike gap, never above the best bid, with the 10 s Binance pull. One unpaired clip open, 4 clips per side at most.'),
    ('btc_lab_microbid_5m', 300, 'Lab M17 microprice bid — BTC 5m',
     'Maker. Both sides one tick under the microprice (size-weighted mid), never above the best bid, while the microprice is 20 to 80c; 10 s Binance pull. One unpaired clip open, 4 clips per side at most.'),
    ('btc_lab_microbid_15m', 900, 'Lab M17 microprice bid — BTC 15m',
     'Maker. Both sides one tick under the microprice (size-weighted mid), never above the best bid, while the microprice is 20 to 80c; 10 s Binance pull. One unpaired clip open, 4 clips per side at most.')
) AS v(strat_name, monitor_interval, title, description)
WHERE NOT EXISTS (
    SELECT 1
    FROM strategy s
    WHERE s.user_id IS NULL
      AND s.strat_name = v.strat_name
);
