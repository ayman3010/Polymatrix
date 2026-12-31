-- 1h end-game taker (live probe of strategy-lab/mechanism_hour_endgame_v2.md, rule frozen Nov 13 in 69512eac).
-- Rule: _workers/services/strategies/lab/stale_ask.py ENDGAME_S, LabStrategy._endgame_event. Insert only.
-- Apply by hand on the box (deploy/box/create_probe_bots.py --migration applies it too).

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
SELECT v.strat_name, 0, 1, 3600, 0, 0, 0, NULL, 5, NULL, v.title,
       'Probe. In the last 30 s of the hour, on each Binance trade: the side whose fair value from the Binance 1h '
       'candle (close vs open) is 1c or more above its best ask (50c to 99c) plus the fee gets one FAK of 5 shares '
       'capped at that ask. One fill per market; 1 s after a kill. Measures the hold and the fill rate on 1h markets.'
FROM (VALUES
    ('btc_lab_hourendtk_1h', 'Lab 1h end-game taker — BTC 1h'),
    ('eth_lab_hourendtk_1h', 'Lab 1h end-game taker — ETH 1h'),
    ('sol_lab_hourendtk_1h', 'Lab 1h end-game taker — SOL 1h'),
    ('xrp_lab_hourendtk_1h', 'Lab 1h end-game taker — XRP 1h')
) AS v(strat_name, title)
WHERE NOT EXISTS (
    SELECT 1
    FROM strategy s
    WHERE s.user_id IS NULL
      AND s.strat_name = v.strat_name
);
