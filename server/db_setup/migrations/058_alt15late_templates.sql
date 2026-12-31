-- SOL 15m late touch maker, paper explore bot (alt15late, 2026-11-22). Rule: _workers/services/strategies/lab/alt15_maker.py
-- (the alt15mk quote, stop at end - 3 s). Insert only.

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
       'Paper. From 2 s after the start to 3 s before the end of each 15m window: a 5-share post-only bid on each '
       'token at the other makers'' best bid in 5c to 95c (setting band_hi), under the ask; at most 15 shares more '
       'of one token than the other; with margin_cents >= 0 only when the TWAP fair value is that far over the bid.'
FROM (VALUES
    ('sol_lab_alt15late_15m', 'Lab alt 15m late touch maker — SOL 15m')
) AS v(strat_name, title)
WHERE NOT EXISTS (
    SELECT 1
    FROM strategy s
    WHERE s.user_id IS NULL
      AND s.strat_name = v.strat_name
);
