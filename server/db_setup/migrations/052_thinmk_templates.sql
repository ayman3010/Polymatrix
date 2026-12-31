-- Thin-coin 5m maker probe (copy-top P3; strategy-lab/mechanism_copy_thin5m_open.md section 6, probe v1 frozen Nov 14).
-- Rule: _workers/services/strategies/lab/thin_maker.py (`thinmk`), fair value from the Chainlink TWAP model with the
-- Binance spot lead. Insert only. Apply by hand on the box (deploy/box/create_probe_bots.py --migration applies it too).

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
       'Probe. First 180 s of each 5m window: a 5-share post-only bid on a token at the other makers'' best bid when '
       'the TWAP fair value (Binance lead) is at least 1c over it, in 20c to 80c; cancelled when the fair value moves '
       'under bid + 1c, moved with the best bid; no new bid when the Binance stream is quiet for 2 s or the Chainlink '
       'report is older than 3 s; one fill per token. Measures our queue place, fill rate, fill time and markouts.'
FROM (VALUES
    ('doge_lab_thinmk_5m', 'Lab thin-coin maker probe — DOGE 5m'),
    ('bnb_lab_thinmk_5m', 'Lab thin-coin maker probe — BNB 5m'),
    ('hype_lab_thinmk_5m', 'Lab thin-coin maker probe — HYPE 5m')
) AS v(strat_name, title)
WHERE NOT EXISTS (
    SELECT 1
    FROM strategy s
    WHERE s.user_id IS NULL
      AND s.strat_name = v.strat_name
);
