-- Touch probe (queue-place probe, Nov 13): strategy-lab/probe_plan_queue_place.md, stage 1 on ETH 5m; the other coins
-- are for later stages. Rule: _workers/services/strategies/lab/rules.py `_touchprobe`. Insert only.
-- Apply by hand on the box (deploy/box/create_probe_bots.py applies it too).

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
SELECT v.strat_name, 0, 1, 300, 0, 0, 0, NULL, 1, NULL, v.title,
       'Probe. A plain 5-share bid at the best bid of each token (20c to 80c) while the level holds other makers; '
       'kept while it is the best bid; one fill per token and market. Measures our real queue place.'
FROM (VALUES
    ('eth_lab_touchprobe_5m', 'Lab touch probe — ETH 5m'),
    ('sol_lab_touchprobe_5m', 'Lab touch probe — SOL 5m'),
    ('btc_lab_touchprobe_5m', 'Lab touch probe — BTC 5m'),
    ('xrp_lab_touchprobe_5m', 'Lab touch probe — XRP 5m')
) AS v(strat_name, title)
WHERE NOT EXISTS (
    SELECT 1
    FROM strategy s
    WHERE s.user_id IS NULL
      AND s.strat_name = v.strat_name
);
