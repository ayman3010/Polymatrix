BEGIN;

-- Hold writes while the historical balances and timestamps are reconciled.
LOCK TABLE future_orders IN SHARE ROW EXCLUSIVE MODE;
LOCK TABLE strategy_instance IN SHARE ROW EXCLUSIVE MODE;

ALTER TABLE future_orders
    ADD COLUMN IF NOT EXISTS settled_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS settlement_time_estimated BOOLEAN NOT NULL DEFAULT FALSE;

-- The old schema has no settlement time. Preserve its last update as an
-- explicitly estimated timestamp for already-settled fills.
UPDATE future_orders
SET settled_at = updated_at AT TIME ZONE 'UTC',
    settlement_time_estimated = TRUE
WHERE status = 'filled' AND pnl IS NOT NULL AND settled_at IS NULL;

CREATE OR REPLACE FUNCTION stamp_future_order_settlement()
RETURNS TRIGGER AS $$
BEGIN
    IF OLD.pnl IS NULL AND NEW.pnl IS NOT NULL THEN
        NEW.settled_at = CURRENT_TIMESTAMP;
        NEW.settlement_time_estimated = FALSE;
    ELSIF NEW.pnl IS NULL THEN
        NEW.settled_at = NULL;
        NEW.settlement_time_estimated = FALSE;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_stamp_future_order_settlement ON future_orders;
CREATE TRIGGER trg_stamp_future_order_settlement
BEFORE UPDATE OF pnl ON future_orders
FOR EACH ROW EXECUTE FUNCTION stamp_future_order_settlement();

-- Add the change to the stored total under the strategy row lock. Recomputing
-- SUM from a concurrent statement snapshot can lose another settlement.
CREATE OR REPLACE FUNCTION update_strategy_instance_pnl()
RETURNS TRIGGER AS $$
DECLARE
    old_value NUMERIC;
    new_value NUMERIC;
BEGIN
    old_value := CASE WHEN OLD.status = 'filled' THEN COALESCE(OLD.pnl, 0) ELSE 0 END;
    new_value := CASE WHEN NEW.status = 'filled' THEN COALESCE(NEW.pnl, 0) ELSE 0 END;
    IF OLD.strat_id IS NOT DISTINCT FROM NEW.strat_id THEN
        IF NEW.strat_id IS NOT NULL AND new_value <> old_value THEN
            UPDATE strategy_instance
            SET strat_pnl = COALESCE(strat_pnl, 0) + new_value - old_value
            WHERE strat_instance_id = NEW.strat_id;
        END IF;
    ELSE
        IF OLD.strat_id IS NOT NULL AND old_value <> 0 THEN
            UPDATE strategy_instance
            SET strat_pnl = COALESCE(strat_pnl, 0) - old_value
            WHERE strat_instance_id = OLD.strat_id;
        END IF;
        IF NEW.strat_id IS NOT NULL AND new_value <> 0 THEN
            UPDATE strategy_instance
            SET strat_pnl = COALESCE(strat_pnl, 0) + new_value
            WHERE strat_instance_id = NEW.strat_id;
        END IF;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_update_strategy_instance_pnl ON future_orders;
CREATE TRIGGER trg_update_strategy_instance_pnl
AFTER UPDATE OF pnl, status, strat_id ON future_orders
FOR EACH ROW EXECUTE FUNCTION update_strategy_instance_pnl();

UPDATE strategy_instance AS si
SET strat_pnl = COALESCE((
    SELECT SUM(fo.pnl) FROM future_orders AS fo
    WHERE fo.strat_id = si.strat_instance_id
      AND fo.status = 'filled' AND fo.pnl IS NOT NULL
), 0);

CREATE INDEX IF NOT EXISTS idx_future_orders_settlement_history
ON future_orders (strat_id, user_id, settled_at)
WHERE status = 'filled' AND pnl IS NOT NULL;

COMMIT;
