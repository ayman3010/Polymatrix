-- Alt own-move taker altz, paper bots (2026-11-22). Rule: the stale-ask taker with setting event_move_z
-- (_workers/services/strategies/lab/stale_ask.py; strategy-lab/mechanism_altz_staleask.md). Insert only.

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
SELECT v.strat_name, 0, 1, 300, 0, 0, 0, NULL, 5, NULL, v.title,
       'Taker. After a Binance perp move of the bot''s event size within 1 s (event_move_bp, or event_move_z times '
       'the coin''s own 1 s volatility), buys the side of the move with a FAK up to the bot''s limit.'
FROM (VALUES
    ('eth_lab_staleask_5m', 'Lab stale ask after a Binance move — ETH 5m'),
    ('sol_lab_staleask_5m', 'Lab stale ask after a Binance move — SOL 5m'),
    ('xrp_lab_staleask_5m', 'Lab stale ask after a Binance move — XRP 5m')
) AS v(strat_name, title)
WHERE NOT EXISTS (
    SELECT 1
    FROM strategy s
    WHERE s.user_id IS NULL
      AND s.strat_name = v.strat_name
);
