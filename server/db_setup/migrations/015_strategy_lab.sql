-- Global catalogue entries for the strategy lab (paper only): small rule-based strategies compared side by side,
-- plus titles for new coin/interval copies of existing maker strategies. Rules: _workers/services/strategies/lab/rules.py.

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
    ('btc_lab_coinflip_5m', 300, 'Lab T1 coin flip (control) — BTC 5m',
     'Control. Buys a random side at the ask 30 s after the open. Shows what the taker fee and the spread cost with no signal.'),
    ('btc_lab_streak_5m', 300, 'Lab T2 streak — BTC 5m',
     'Buys the side that won the previous window, 20 to 60 s after the open, when its ask is 30 to 70c.'),
    ('btc_lab_reverse_5m', 300, 'Lab T3 reversal — BTC 5m',
     'Buys the side that lost the previous window, 20 to 60 s after the open, when its ask is 30 to 70c.'),
    ('btc_lab_momentum_5m', 300, 'Lab T4 Binance momentum — BTC 5m',
     'After a Binance move of at least 2 sigma (and 2 bp) in 30 s, buys the side the move favours at an ask of 25 to 75c. From 30 s after the open to 60 s before the end.'),
    ('btc_lab_fade_5m', 300, 'Lab T5 Binance fade — BTC 5m',
     'After a Binance move of at least 2 sigma (and 2 bp) in 30 s, buys the other side at an ask of 20 to 75c. From 30 s after the open to 60 s before the end.'),
    ('btc_lab_fairvalue_5m', 300, 'Lab T6 TWAP fair value — BTC 5m',
     'Buys a side when the Chainlink TWAP fair value is at least 5c above its ask plus the taker fee. From 30 s after the open to 30 s before the end.'),
    ('btc_lab_openfair_5m', 300, 'Lab T7 opening fair value — BTC 5m',
     'In the first 45 s, buys a side when the TWAP fair value with the Binance lead is at least 2c above its ask plus the fee (the strike is the TWAP of the minute before the open).'),
    ('btc_lab_lastsec_5m', 300, 'Lab T8 last seconds — BTC 5m',
     '10 to 4 s before the end, buys the favoured side when the TWAP fair value with the Binance lead is at least 1c above its ask plus the fee, at an ask up to 99c.'),
    ('btc_lab_lastsec_15m', 900, 'Lab T8 last seconds — BTC 15m',
     '10 to 4 s before the end, buys the favoured side when the TWAP fair value with the Binance lead is at least 1c above its ask plus the fee, at an ask up to 99c.'),
    ('eth_lab_lastsec_5m', 300, 'Lab T8 last seconds — ETH 5m',
     '10 to 4 s before the end, buys the favoured side when the TWAP fair value with the Binance lead is at least 1c above its ask plus the fee, at an ask up to 99c.'),
    ('btc_lab_fav8090_5m', 300, 'Lab T9 80-90c favourite — BTC 5m',
     '60 to 45 s before the end, buys the favourite when its ask is 80 to 90c.'),
    ('btc_lab_prewindow_15m', 1200, 'Lab M1 pre-window bids — BTC 15m',
     'Maker. In the 5 minutes before the open, bids on Up and Down 2c under each mid (mid 20 to 80c, spread at most 3c), one clip per side.'),
    ('btc_lab_deepmaker_15m', 900, 'Lab M2 deep two-sided maker — BTC 15m',
     'Maker. From 15 s after the open to 75 s before the end, bids on both sides 2c under each mid. Pulls a side for 5 s after a 3 bp Binance move in 2 s against it. One clip open at most, 4 clips per side.'),
    ('btc_lab_spotbid_5m', 300, 'Lab M3 spot-move bid — BTC 5m',
     'Maker. After a 1.5 sigma Binance move in 5 s, bids at the best bid of the side the move favours for 10 s (bid 20 to 80c). One clip per window.'),
    ('btc_lab_favbid_5m', 300, 'Lab M4 90c+ favourite bid — BTC 5m',
     'Maker. From 120 s to 20 s before the end, bids at the favourite''s best bid when it is 90 to 97c. One clip per window.'),
    ('btc_lab_calmbid_5m', 300, 'Lab M5 calm-book fair bid — BTC 5m',
     'Maker. In a 1c-spread book with no 2 bp Binance move in 2 s, bids on a side with TWAP fair value of at least 60c, at the lower of its best bid and the fair value minus 2c. One clip per window.'),
    ('btc_late_favourite_maker_15m', 60, 'Late favourite maker — BTC 15m',
     'The BTC 5m late-favourite maker rule on 15-minute markets: bids on the 97.0 to 99.5c favourite in the last 15 s when the TWAP lock z is at least 3.5.'),
    ('eth_late_favourite_maker_5m', 60, 'Late favourite maker — ETH 5m',
     'The BTC 5m late-favourite maker rule on ETH 5-minute markets: bids on the 97.0 to 99.5c favourite in the last 15 s when the TWAP lock z is at least 3.5.'),
    ('btc_updown_maker_5m', 300, 'Up/Down maker — BTC 5m',
     'The BTC 15m two-sided maker rule on 5-minute markets; it stops quoting 2 minutes before the end.')
) AS v(strat_name, monitor_interval, title, description)
WHERE NOT EXISTS (
    SELECT 1
    FROM strategy s
    WHERE s.user_id IS NULL
      AND s.strat_name = v.strat_name
);
