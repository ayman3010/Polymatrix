-- Signal bid on BTC 5m (paper only, Oct 30): strategy-lab/mechanism_signal_bid.md, H1 of research/trader-dsp
-- (wallet 0xc533). Rule: _workers/services/strategies/lab/rules.py (_signalbid), frozen in commit 01e519b1.
-- Apply by hand on the box.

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
    ('btc_lab_signalbid_5m', 300, 'Lab signal bid — BTC 5m',
     'Maker. After a 1 s Binance move of 0.3 bp or more toward a side, a 5-share bid one tick above that side''s '
     'best bid for 2 s; cancelled on a 0.3 bp move against it. 20c to 80c, up to 4 fills per side.')
) AS v(strat_name, monitor_interval, title, description)
WHERE NOT EXISTS (
    SELECT 1
    FROM strategy s
    WHERE s.user_id IS NULL
      AND s.strat_name = v.strat_name
);
