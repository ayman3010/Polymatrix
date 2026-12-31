-- Migration 007: PnL rollup trigger from future_orders to strategy_instance
-- future_orders.strat_id already FKs to strategy_instance.strat_instance_id

-- Trigger function: sums pnl of all future_orders for the linked strategy_instance
CREATE OR REPLACE FUNCTION update_strategy_instance_pnl()
RETURNS TRIGGER AS $$
BEGIN
  IF NEW.strat_id IS NULL THEN
    RETURN NEW;
  END IF;

  UPDATE strategy_instance
  SET strat_pnl = (
    SELECT COALESCE(SUM(pnl), 0)
    FROM future_orders
    WHERE strat_id = NEW.strat_id
      AND pnl IS NOT NULL
  )
  WHERE strat_instance_id = NEW.strat_id;

  RETURN NEW;
END;
$$ LANGUAGE plpgsql;

-- Trigger: fires only after UPDATE of pnl on future_orders
DROP TRIGGER IF EXISTS trg_update_strategy_instance_pnl ON future_orders;

CREATE TRIGGER trg_update_strategy_instance_pnl
AFTER UPDATE OF pnl
ON future_orders
FOR EACH ROW
EXECUTE FUNCTION update_strategy_instance_pnl();
