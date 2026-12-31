# Strategy System

How automated trading strategies work in this platform — what each one does, and enough technical context to extend them.

For API, workers, and persistence, see [ARCHITECTURE.md](./ARCHITECTURE.md).

---

## How it works (shared)

A **strategy** is pluggable decision logic. The worker watches Polymarket order books and executes trades when conditions are met.

**Three layers:**

| Layer | Table | What it is |
|-------|-------|------------|
| Template | `strategy` | Catalog entry with defaults (and optional ML artifact) |
| Bot | `strategy_instance` | User's configured run of a template |
| Order | `future_orders` | One conditional trade the worker monitors |

Templates are seeded in production DB (global) or created via model upload (user-owned). Users create bots in the UI — defaults are prefilled and editable — then activate them.

**Order lifecycle:**

```
pending → loaded → started → filled
                  ↓
              cancelled / expired
```

- **pending** — created, waiting until `monitor_interval` before market expiry
- **loaded** — in memory; strategy decides whether to arm or drop
- **started** — armed; strategy watches for execution trigger
- **filled** — bought on the CLOB

**Strategy hooks** (each implementation picks what it needs):

| Hook | Purpose |
|------|---------|
| `generate_strategy_orders` | Create orders for the next market window |
| `promote_loaded_order` | Arm (`started`) or cancel a loaded order |
| `check_trigger_condition` | Fire execution on a started order |
| `post_order_execution_strategy_specifics` | After a fill (e.g. hedge adjustments) |

**Routing:** `strat_name` on each order maps to a class via `OrderController`:

| `strat_name` contains | Class |
|------------------------|-------|
| `_crypto_model_` | `CryptoModelStrategy` |
| `_crypto_updown_` | `CryptoUpDownStrategy` |
| *(else)* | `SimpleOrderStrategy` (unused fallback) |

Crypto strategies use `strat_name` like `5min_crypto_updown_btcusdt` → market slug `btcusdt-updown-5m-{timestamp}`.

---

## Strategies

### CryptoUpDown — hedged bet with rescue

**Routing:** `_crypto_updown_`  
**Intent:** Not a directional pick. Enter when price is tradeable, then hedge with a **rescue bet** on the opposite token if the market reverses.

For each market window the bot creates **two symmetrical future orders** — one on YES (up), one on NO (down). When monitoring starts (`monitor_interval` before expiry), each side is evaluated independently.

**Case 1 — price is inside the bounds**

Example: YES is at 50¢, within `(low_bound, high_bound]`.

- Arm that side (and possibly both, if both are in bounds).
- When price hits the trigger (e.g. 90¢), buy that token.
- Keep monitoring the **opposite** token as a rescue bet — if price crashes the other way, buy it to offset losses. After a fill, the sibling order's trigger is lowered to make this easier.

**Case 2 — price is outside the bounds**

Example: YES is at 80¢ — stretched, outside bounds.

- Drop the YES order.
- Arm the **NO** order (~20¢) — waiting for YES to crash (NO to rise).
- Same rescue-bet logic after a fill.

**In code:** bounds gate promotion; price threshold gates execution; post-fill adjusts the sibling order. See `crypto_updown_strategy.py`.

---

### CryptoModel — directional bet

**Routing:** `_crypto_model_`  
**Intent:** Use the ML model's prediction to pick **one direction** — up or down. No paired hedge.

For each window, two orders are still created (up + down), but at promotion the model runs on live crypto features and **only arms the side it favours** (probability ≥ 0.5). The other is cancelled.

- Artifacts live in S3; features must match `server/_shared/crypto_model_features.py`.
- **Trigger is temporarily disabled** (`check_trigger_condition` returns `False`). Intended behaviour once re-enabled: same price trigger as UpDown on the armed side.

**In code:** `crypto_model_strategy.py`.

---

### SimpleOrderStrategy — unused placeholder

**Routing:** default fallback  
**Intent:** Generic price-threshold logic for non-crypto manual orders. Not used in production today.

---

## Adding a new strategy

1. Subclass `OrderStrategy` with a `STRAT_NAME_SEGMENT` for routing.
2. Implement the hooks your logic needs.
3. Register in `OrderController`.
4. Seed a `strategy` template row.
5. Update UI classification if needed.

New strategies can target any market — crypto slug helpers are optional, not required.

---

## Key files

| File | Role |
|------|------|
| `server/_workers/services/strategies/order_strategy.py` | Base class |
| `server/_workers/services/strategies/crypto_updown_strategy.py` | UpDown |
| `server/_workers/services/strategies/crypto_model_strategy.py` | Model |
| `server/_workers/services/monitoring/order_controller.py` | Routing |
| `server/_workers/orderbook_monitor_worker.py` | Worker entrypoint |
| `server/_api/bots_api.py` | Templates & bots API |
| `client/src/components/CreateBotModal.tsx` | Bot creation UI |
