-- Gold 15m maker probe (strategy-lab/mechanism_gold_maker.md, rule v1 frozen Nov 13). Rule:
-- _workers/services/strategies/lab/gold_maker.py (`goldmk`), fed by the Binance XAUUSDT futures trades. Insert only.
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
SELECT v.strat_name, 0, 1, 900, 0, 0, 0, NULL, 5, NULL, v.title,
       'Probe. Minutes 0 to 5 of each gold 15m window: a 5-share post-only bid on each token at min(best bid, '
       'fair - 1c), the fair value from the Binance XAUUSDT futures and the market''s priceToBeat; re-quoted on a 2c '
       'fair move; no bids on a futures trade older than 1 s or outside the gold session; one fill per token. '
       'Measures our queue place, fill rate, fill time and markouts on gold.'
FROM (VALUES
    ('xau_lab_goldmk_15m', 'Lab gold maker probe — XAU 15m')
) AS v(strat_name, title)
WHERE NOT EXISTS (
    SELECT 1
    FROM strategy s
    WHERE s.user_id IS NULL
      AND s.strat_name = v.strat_name
);
