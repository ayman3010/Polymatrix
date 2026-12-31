-- One stale-ask template (Oct 24): the margin twins of 029 are the same strategy with another limit, so the limit
-- is now a bot setting, updown_parameters.margin_cents (limit = fair - margin_cents / 100), read by
-- _workers/services/strategies/lab/stale_ask.py (margin_for). Each bot keeps its id, its history and its margin.
-- Rows made before this keep their old name and no setting; the code still reads their margin from the name.
-- Run between two 5-minute windows.

BEGIN;

UPDATE strategy_instance
SET updown_parameters = jsonb_build_object('margin_cents', v.margin_cents,
                                            'budget_usdc', COALESCE(strategy_instance.order_size_usdc, 5)),
    strat_name = 'btc_lab_staleask_5m'
FROM (VALUES
    ('btc_lab_staleask_5m', 3),
    ('btc_lab_staleaskm2_5m', 2),
    ('btc_lab_staleaskm1_5m', 1),
    ('btc_lab_staleaskm0_5m', 0),
    ('btc_lab_staleaskp2_5m', -2)
) AS v(strat_name, margin_cents)
WHERE strategy_instance.strat_name = v.strat_name
  AND (strategy_instance.updown_parameters IS NULL
       OR NOT strategy_instance.updown_parameters ? 'margin_cents');

DELETE FROM strategy
WHERE user_id IS NULL
  AND strat_name IN ('btc_lab_staleaskm2_5m', 'btc_lab_staleaskm1_5m', 'btc_lab_staleaskm0_5m',
                     'btc_lab_staleaskp2_5m');

UPDATE strategy
SET description = 'Taker. After a Binance move (5c fair-value move within 1 s), buys the asks at fair minus the '
                  'bot''s margin (default 3c) or lower.'
WHERE user_id IS NULL
  AND strat_name = 'btc_lab_staleask_5m';

COMMIT;
