-- Drop the expiry trigger. It deleted any row that was not 'filled' when the row was written more than
-- 5 minutes after its end, with no check for an order on the exchange. A late write of a live row (the
-- startup reconcile booking a fill, or the 'expired' mark after the worker was down) then deleted the
-- only record of a real order.
-- The worker's expiry job (_expire_overdue_orders in orderbook_monitor_service.py) deletes ended rows
-- and keeps the rows that may be on the exchange. This file deletes no rows.

DROP TRIGGER IF EXISTS trg_future_orders_expiry ON future_orders;
DROP FUNCTION IF EXISTS delete_expired_future_order();
