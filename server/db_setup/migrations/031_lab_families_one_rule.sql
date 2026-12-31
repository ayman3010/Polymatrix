-- One rule per lab family (Oct 24): the twins of spot10, deepmaker, spotbid, trailbid and microbid changed one
-- number of their base rule, so that number is now a bot setting in updown_parameters, read by
-- _workers/services/strategies/lab/rules.py (resolve, LEGACY_RULES). Each bot keeps its id, its history and its
-- behaviour. Rows made before this keep their old name and no setting; the code still reads the old name.
-- Base bots get their default settings and their clip (budget_usdc). Run between two windows.

BEGIN;

CREATE TEMP TABLE lab_family (old_rule text, base_rule text, settings jsonb) ON COMMIT DROP;
INSERT INTO lab_family VALUES
    ('spot10', 'spot10', '{"min_bid_cents": 0, "scratch": 0}'),
    ('spot10fav', 'spot10', '{"min_bid_cents": 55, "scratch": 0}'),
    ('spot10floor', 'spot10', '{"min_bid_cents": 10, "scratch": 0}'),
    ('spot10scratch', 'spot10', '{"min_bid_cents": 0, "scratch": 1}'),
    ('spot10sig', 'spot10', '{"min_bid_cents": 0, "scratch": 2}'),
    ('deepmaker', 'deepmaker', '{"scratch": 0}'),
    ('deepscratch', 'deepmaker', '{"scratch": 1}'),
    ('deepsig', 'deepmaker', '{"scratch": 2}'),
    ('spotbid', 'spotbid', '{"scratch": 0}'),
    ('spotbidscratch', 'spotbid', '{"scratch": 1}'),
    ('trailbid', 'trailbid', '{"band_low_cents": 10, "band_high_cents": 45}'),
    ('trailbid30', 'trailbid', '{"band_low_cents": 30, "band_high_cents": 45}'),
    ('microbid', 'microbid', '{"fav_only": 0}'),
    ('microfav', 'microbid', '{"fav_only": 1}');

UPDATE strategy_instance si
SET updown_parameters = f.settings || jsonb_build_object('budget_usdc', COALESCE(si.order_size_usdc, 5)),
    strat_name = regexp_replace(si.strat_name, '_lab_' || f.old_rule || '_', '_lab_' || f.base_rule || '_')
FROM lab_family f
WHERE si.strat_name ~ ('^[a-z0-9]+_lab_' || f.old_rule || '_[a-z0-9]+$')
  AND (si.updown_parameters IS NULL OR NOT si.updown_parameters ? 'budget_usdc');

-- An old twin template goes when its base template exists (all of them in 016 to 025); one without a base stays
-- and still works through its old name.
DELETE FROM strategy s
USING lab_family f
WHERE s.user_id IS NULL
  AND f.old_rule <> f.base_rule
  AND s.strat_name ~ ('^[a-z0-9]+_lab_' || f.old_rule || '_[a-z0-9]+$')
  AND EXISTS (
      SELECT 1
      FROM strategy b
      WHERE b.user_id IS NULL
        AND b.strat_name = regexp_replace(s.strat_name, '_lab_' || f.old_rule || '_', '_lab_' || f.base_rule || '_')
  );

COMMIT;
