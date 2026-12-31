-- Migration 006: add stop_loss and strat_pnl to strategy_instance, and default_stop_loss to strategy

ALTER TABLE strategy
ADD COLUMN IF NOT EXISTS default_stop_loss NUMERIC(20,8) NULL;

ALTER TABLE strategy_instance
ADD COLUMN IF NOT EXISTS stop_loss NUMERIC(20,8) NULL;

ALTER TABLE strategy_instance
ADD COLUMN IF NOT EXISTS strat_pnl NUMERIC(20,8) NULL;
