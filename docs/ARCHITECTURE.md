# Polymarket Profiler Architecture

## Overview

This application is a hybrid trading and analytics platform built around Polymarket data.
It has four primary runtime areas:

1. `client/`: a React + Vite single-page application.
2. `server/app.py`: a Flask API and production static-file server.
3. `server/_workers/`: background workers for market monitoring, crypto price streaming, strategy execution, and redemption.
4. `server/db_setup/`: PostgreSQL schema for users, credentials, strategies, bots, and future orders.

At a high level, the platform combines:

- Public market intelligence: trader profiles, positions, events, markets, Trump RSS, FedWatch data.
- Private user automation: authenticated users upload model artifacts, create strategies/bots, and place future orders.
- Background execution: workers subscribe to Polymarket streams, maintain live feature state, and execute eligible orders with user-specific Polymarket credentials.

## Runtime Architecture

```mermaid
flowchart LR
    U[Browser] --> FE[React SPA<br/>client/src]
    FE -->|/api/*| API[Flask API<br/>server/app.py]
    API --> SVC[Service Layer<br/>server/_services]
    SVC --> PM[Polymarket API/CLOB]
    SVC --> EXT[External Data Sources]
    SVC --> DB[(PostgreSQL)]
    SVC --> OBJ[(S3-compatible Object Storage)]

    W1[Orderbook Monitor Worker] --> PMWS[Polymarket Market WebSocket]
    W2[Crypto Price Worker] --> RTDS[Polymarket RTDS Crypto WebSocket]
    W1 --> DB
    W1 --> PM
    W2 --> LOG[JSONL Log Files]
    W1 --> EXEC[Order Execution Service]
    EXEC --> PM
    EXEC --> DB
```

## Frontend

The frontend is a client-rendered SPA under `client/src`.

Core structure:

- Routing: `wouter` in [client/src/App.tsx](../client/src/App.tsx)
- Data fetching and cache: TanStack Query in [client/src/lib/queryClient.ts](../client/src/lib/queryClient.ts)
- Styling/UI: TailwindCSS + Radix/shadcn components
- Build/dev: Vite in [vite.config.ts](../vite.config.ts)

Primary screens:

- `/`: dashboard/home
- `/events`, `/event/:slug`
- `/markets`, `/market/:slug`
- `/traders`, `/trader/:traderId`
- `/search`
- `/me`: authenticated user profile, future orders, strategies
- `/settings`

Frontend integration pattern:

- In development, Vite proxies `/api` to Flask on `localhost:5001`.
- In production, Flask serves the compiled SPA from `dist/public`.
- The UI uses direct `fetch` or `apiClient` wrappers to hit Flask endpoints.
- Auth state is mostly token-driven on the client via `localStorage`.

## Backend API

The Flask application is defined in [server/app.py](../server/app.py).

Responsibilities:

- Registers blueprints for auth, traders, markets, events, future orders, and bots.
- Exposes `/health`.
- Serves Swagger docs.
- Serves the built SPA in production.

### API Modules

- [server/_api/traders_api.py](../server/_api/traders_api.py)
  Trader profiles, positions, realized PnL, wallet balance, activity, transactions.

- [server/_api/markets_api.py](../server/_api/markets_api.py)
  Order books, price history, prices, midpoints, holders, market search.

- [server/_api/events_api.py](../server/_api/events_api.py)
  Public search, event details, Black-Scholes predictions, Trump feed, FedWatch.

- [server/_api/auth_api.py](../server/_api/auth_api.py)
  User registration, login, refresh, logout, current-user lookup.

- [server/_api/future_orders_api.py](../server/_api/future_orders_api.py)
  Create, list, fetch, and cancel future orders.

- [server/_api/bots_api.py](../server/_api/bots_api.py)
  Strategy templates, uploaded model validation, bot lifecycle, strategy instance generation.

## Dependency and Service Layer

The backend uses a singleton container in [server/_core/service_container.py](../server/_core/service_container.py).

It wires:

- `PolymarketAPIService`
- `MarketService`
- `TraderService`
- `EventService`
- `TrumpService`
- `FedWatchService`

Supporting infrastructure services:

- [server/_core/database_service.py](../server/_core/database_service.py)
  Threaded Postgres connection pool and query execution.

- [server/_core/object_storage_service.py](../server/_core/object_storage_service.py)
  S3-compatible storage for model artifacts.

- [server/_core/encryption_service.py](../server/_core/encryption_service.py)
  Encrypts/decrypts user Polymarket credentials before persistence.

## External Integrations

### Polymarket

[server/_clients/polymarket_api_service.py](../server/_clients/polymarket_api_service.py) is the main integration layer.

It spans:

- Gamma/Data API reads for events, markets, profiles, prices, holders.
- CLOB authenticated trading for order execution.
- Per-user authenticated CLOB clients loaded from encrypted DB credentials.
- Position redemption through Polygon contracts.

### Other external sources

- [server/_clients/binance_api_service.py](../server/_clients/binance_api_service.py)
  Spot prices, klines, realized volatility, options data.

- [server/_clients/polygonscan_service.py](../server/_clients/polygonscan_service.py)
  Polygon USDC balance and transaction lookup.

- [server/_clients/trump_service.py](../server/_clients/trump_service.py)
  Truth Social RSS ingestion.

- [server/_clients/fedwatch_service.py](../server/_clients/fedwatch_service.py)
  FedWatch scraping and parsing.

## Persistence Model

Primary persistence is PostgreSQL, defined in [server/db_setup/schema.sql](../server/db_setup/schema.sql).

Core entities:

- `users`
  Application identities.

- `user_credentials`
  Encrypted Polymarket trading credentials per user.

- `strategy`
  Strategy templates, optionally user-owned, optionally backed by uploaded model artifacts.

- `strategy_instance`
  Instantiated bots/strategy runs for a user.

- `future_orders`
  Conditional orders monitored and executed by workers.

Supporting behavior:

- `future_orders.pnl` rolls up into `strategy_instance.strat_pnl` via DB trigger.
- Model artifacts can live in object storage and be referenced from `strategy.artifact_storage_key`.

## Worker Architecture

The application’s automated trading behavior is implemented in background workers.

### 1. Crypto Price Worker

Entrypoint: [server/_workers/crypto_price_worker.py](../server/_workers/crypto_price_worker.py)

Responsibilities:

- Connects to Polymarket RTDS `crypto_prices`.
- Normalizes incoming ticks.
- Appends price updates to JSONL logs.

Core stream service:

- [server/_workers/services/streams/crypto_price_stream_service.py](../server/_workers/services/streams/crypto_price_stream_service.py)

Feature generation:

- [server/_workers/services/streams/feature_builder.py](../server/_workers/services/streams/feature_builder.py)
- [server/_shared/crypto_model_features.py](../server/_shared/crypto_model_features.py)

This subsystem:

- Bootstraps short history from Binance klines.
- Maintains rolling tick state per symbol.
- Produces live model-facing features such as short-window returns, realized vol, moneyness, and time-to-expiry.

### 2. Orderbook Monitor Worker

Entrypoint: [server/_workers/orderbook_monitor_worker.py](../server/_workers/orderbook_monitor_worker.py)

Responsibilities:

- Starts the order book monitor service.
- Starts the crypto price stream for feature-fed strategies.
- Polls strategy instances from the DB.
- Periodically redeems positions for users with unsettled strategy PnL.

Core components:

- [server/_workers/services/monitoring/orderbook_monitor_service.py](../server/_workers/services/monitoring/orderbook_monitor_service.py)
- [server/_workers/services/streams/polymarket_data_stream_service.py](../server/_workers/services/streams/polymarket_data_stream_service.py)
- [server/_workers/services/execution/order_execution_service.py](../server/_workers/services/execution/order_execution_service.py)
- [server/_workers/services/monitoring/order_controller.py](../server/_workers/services/monitoring/order_controller.py)

### 3. Strategy Implementations

Strategy execution is pluggable through concrete implementations under `server/_workers/services/strategies/`.

Key implementations:

- `simple_order_strategy.py`
  Generic threshold-based order triggering.

- `crypto_updown_strategy.py`
  Crypto directional market logic.

- `crypto_model_strategy.py`
  Uses live crypto feature snapshots and model artifacts for strategy decisions.

Common contract:

- `order_strategy.py`

## Main Execution Flows

### A. Public analytics flow

```mermaid
sequenceDiagram
    participant Browser
    participant React
    participant Flask
    participant Service
    participant External

    Browser->>React: Open trader/event/market page
    React->>Flask: GET /api/...
    Flask->>Service: Delegate to service/client layer
    Service->>External: Query Polymarket / Polygon / RSS / FedWatch
    External-->>Service: Data payload
    Service-->>Flask: Normalized response
    Flask-->>React: JSON
    React-->>Browser: Render analytics UI
```

### B. User strategy onboarding flow

```mermaid
sequenceDiagram
    participant User
    participant React
    participant Flask
    participant Auth
    participant DB
    participant ObjectStore

    User->>React: Register or login
    React->>Flask: /api/auth/register or /api/auth/login
    Flask->>Auth: Validate credentials and wallet proof
    Auth->>DB: Persist/fetch user + encrypted Polymarket credentials
    DB-->>Auth: User record
    Auth-->>React: JWT tokens + user metadata

    User->>React: Upload model artifact
    React->>Flask: /api/strategies/upload-model
    Flask->>Flask: Validate joblib bundle and feature columns
    Flask->>ObjectStore: Upload artifact bytes
    Flask->>DB: Create strategy template row
    DB-->>React: Strategy metadata
```

### C. Future-order execution flow

```mermaid
sequenceDiagram
    participant User
    participant React
    participant Flask
    participant DB
    participant Worker
    participant PMWS as Polymarket WS
    participant Exec
    participant CLOB

    User->>React: Create future order / bot
    React->>Flask: POST /api/future-orders or /api/bots
    Flask->>DB: Insert pending order / strategy instance
    DB-->>Flask: Stored row

    Worker->>DB: Poll pending + tracked orders
    Worker->>PMWS: Subscribe to relevant token order books
    PMWS-->>Worker: Live price updates
    Worker->>Worker: Promote pending -> loaded -> started
    Worker->>Worker: Evaluate trigger strategy
    Worker->>Exec: Execute order when trigger fires
    Exec->>CLOB: Submit authenticated order using user credentials
    CLOB-->>Exec: Fill / failure response
    Exec->>DB: Update future_orders status, trade hash, pnl metadata
```

### D. Crypto model feature flow

```mermaid
sequenceDiagram
    participant RTDS
    participant CryptoStream
    participant FeatureBuilder
    participant Monitor
    participant Strategy

    RTDS-->>CryptoStream: crypto_prices updates
    CryptoStream->>FeatureBuilder: ingest_tick(symbol, ts, price)
    FeatureBuilder->>FeatureBuilder: Build rolling snapshot
    FeatureBuilder-->>Monitor: Updated symbol features
    Monitor-->>Strategy: Feature snapshot lookup
    Strategy->>Strategy: Evaluate model-trigger logic
```

## ML and Backtesting Subsystem

The repo also contains an offline research and training area in `server/backtesting/`.

Responsibilities:

- Build historical crypto datasets.
- Engineer features matching the live worker feature shape.
- Train and test gradient boosting model artifacts.
- Validate uploaded bundles against the runtime feature contract.

Important files:

- [server/backtesting/tools/build_5m_crypto_dataset.py](../server/backtesting/tools/build_5m_crypto_dataset.py)
- [server/backtesting/replay/](../server/backtesting/replay/)
- [server/backtesting/studies/](../server/backtesting/studies/)
- [server/_services/model_validation_service.py](../server/_services/model_validation_service.py)
- `server/_workers/model_artifacts/*.joblib`

This creates a contract between:

- offline datasets and trained bundles,
- shared feature definitions,
- live worker snapshots used by execution strategies.

## Deployment Shape

Current deployment shape implied by the repository:

- Dev frontend: `vite` on port `5000`
- Dev backend: Flask on port `5001`
- Production web serving: Flask serves `dist/public`
- Background processes: workers are separate Python processes
- Database: PostgreSQL
- Optional object storage: S3-compatible bucket

A production deployment should be treated as at least three processes:

1. Flask API/web server
2. Orderbook monitor worker
3. Crypto price worker

## Important Architectural Characteristics

### Strengths

- Clear separation between UI, API, services, external clients, and workers.
- Worker subsystem is isolated from request/response latency.
- Shared feature definitions reduce drift between training and inference.
- Per-user CLOB client loading supports multi-tenant trading execution.
- Strategy/template split supports reusable models and user-specific bots.

### Current constraints

- The repo contains some stale documentation and historical TS schema files that no longer reflect the Python/Postgres runtime as the source of truth.
- Auth uses client-stored tokens rather than a tighter server-session pattern.
- Some services combine orchestration and infrastructure concerns in the same module, especially around Polymarket and worker execution paths.
- The architecture is operationally multi-process, but there is no explicit infra definition in the repo yet for process supervision, queueing, or container orchestration.

## Source of Truth Map

- Web entrypoint: [server/app.py](../server/app.py)
- Frontend entrypoint: [client/src/main.tsx](../client/src/main.tsx)
- Frontend router: [client/src/App.tsx](../client/src/App.tsx)
- DI container: [server/_core/service_container.py](../server/_core/service_container.py)
- DB schema: [server/db_setup/schema.sql](../server/db_setup/schema.sql)
- Polymarket client: [server/_clients/polymarket_api_service.py](../server/_clients/polymarket_api_service.py)
- Order monitor worker: [server/_workers/orderbook_monitor_worker.py](../server/_workers/orderbook_monitor_worker.py)
- Crypto stream worker: [server/_workers/crypto_price_worker.py](../server/_workers/crypto_price_worker.py)

## Recommended Mental Model

Think of the system as three coupled products:

1. A public Polymarket intelligence UI.
2. A private strategy and future-order management API.
3. A live trading engine driven by background workers and exchange streams.

That split is the real architecture of the application today.
