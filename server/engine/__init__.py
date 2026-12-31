"""One trading engine (docs/engine_plan.md). Step 2 skeleton: nothing in this package sends a live order.

Modules:
    bus.py      in-process event bus (one handler error never stops the others)
    spec.py     bot spec: YAML, validated, versioned by content hash; live specs are immutable
    orders.py   OrderManager state machine, LiveVenue (disabled in this build) and PaperVenue
    fills.py    fill identity (trade_id, our order id) from user-WS trade events; FAILED reverses, CONFIRMED is final
    risk.py     risk gate on in-memory counters (stop, net budget, market cap, day cap, pause set, ledger lag); fails
                closed
    ledger.py   local fsync WAL before each post, async write to engine_order / engine_fill / engine_settle
"""
