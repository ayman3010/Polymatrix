# System Diagrams

These diagrams are split by concern so they stay readable.

## 1. High-Level System

```mermaid
flowchart LR
    user[User]
    fe[React SPA]
    api[Flask API]
    workers[Background Workers]
    db[(PostgreSQL)]
    storage[(Object Storage)]
    external[External APIs]

    user --> fe
    fe --> api
    api --> db
    api --> storage
    api --> external
    workers --> db
    workers --> storage
    workers --> external
```

## 2. Frontend To API Flow

```mermaid
flowchart TD
    browser[Browser]

    subgraph frontend[Frontend]
        spa[React SPA]
        routes[Wouter Routes]
        query[TanStack Query / fetch]
        pages[Pages and Components]
    end

    subgraph backend[Flask]
        app[app.py]
        authApi[auth_api]
        tradersApi[traders_api]
        marketsApi[markets_api]
        eventsApi[events_api]
        futureOrdersApi[future_orders_api]
        botsApi[bots_api]
    end

    browser --> spa
    spa --> routes
    spa --> pages
    pages --> query
    query --> app

    app --> authApi
    app --> tradersApi
    app --> marketsApi
    app --> eventsApi
    app --> futureOrdersApi
    app --> botsApi
```

## 3. Backend Service Layer

```mermaid
flowchart TD
    subgraph api[Flask Blueprints]
        authApi[auth_api]
        tradersApi[traders_api]
        marketsApi[markets_api]
        eventsApi[events_api]
        futureOrdersApi[future_orders_api]
        botsApi[bots_api]
    end

    subgraph services[Services]
        authSvc[AuthService]
        traderSvc[TraderService]
        marketSvc[MarketService]
        eventSvc[EventService]
        futureOrdersSvc[FutureOrdersService]
        modelValidationSvc[ModelValidationService]
    end

    subgraph infra[Infrastructure]
        dbSvc[DatabaseService]
        encryptionSvc[EncryptionService]
        objectStorageSvc[ObjectStorageService]
        container[ServiceContainer]
    end

    authApi --> authSvc
    tradersApi --> traderSvc
    marketsApi --> marketSvc
    eventsApi --> eventSvc
    futureOrdersApi --> futureOrdersSvc
    botsApi --> futureOrdersSvc
    botsApi --> modelValidationSvc

    authSvc --> encryptionSvc
    authSvc --> dbSvc
    traderSvc --> dbSvc
    futureOrdersSvc --> dbSvc
    modelValidationSvc --> objectStorageSvc
    container --> traderSvc
    container --> marketSvc
    container --> eventSvc
```

## 4. External Integrations

```mermaid
flowchart TD
    subgraph server[API and Services]
        traderSvc[TraderService]
        marketSvc[MarketService]
        eventSvc[EventService]
        futureOrdersSvc[FutureOrdersService]
        polymarketClient[PolymarketAPIService]
    end

    subgraph external[External Systems]
        gamma[Polymarket Gamma/Data API]
        clob[Polymarket CLOB]
        polygon[Polygon RPC / Etherscan]
        binance[Binance API]
        trump[Trump RSS]
        fedwatch[FedWatch Source]
    end

    traderSvc --> polymarketClient
    marketSvc --> polymarketClient
    eventSvc --> polymarketClient
    futureOrdersSvc --> polymarketClient

    polymarketClient --> gamma
    polymarketClient --> clob
    traderSvc --> polygon
    eventSvc --> trump
    eventSvc --> fedwatch
    futureOrdersSvc --> binance
```

## 5. Order Monitoring And Execution

```mermaid
flowchart TD
    db[(PostgreSQL)]

    worker[Orderbook Monitor Worker]
    monitor[OrderBookMonitorService]
    ws[PolymarketDataStreamService]
    controller[OrderController]
    strategies[Strategies]
    execution[OrderExecutionService]
    clob[Polymarket CLOB]

    db --> worker
    worker --> monitor
    monitor --> ws
    monitor --> controller
    controller --> strategies
    strategies --> execution
    execution --> clob
    execution --> db
    monitor --> db
```

## 6. Crypto Feature Pipeline

```mermaid
flowchart TD
    rtds[Polymarket RTDS Crypto Stream]
    binance[Binance Klines Bootstrap]

    worker[Crypto Price Worker]
    stream[CryptoPriceStreamService]
    builder[FeatureBuilder]
    shared[crypto_model_features]
    modelStrategy[CryptoModelStrategy]
    logs[(JSONL Logs)]

    worker --> stream
    rtds --> stream
    binance --> stream
    stream --> builder
    builder --> shared
    builder --> modelStrategy
    stream --> logs
```

## 7. Model Upload And Strategy Creation

```mermaid
flowchart TD
    user[Authenticated User]
    ui[React UI]
    botsApi[bots_api]
    validation[ModelValidationService]
    storage[(Object Storage)]
    db[(PostgreSQL)]
    artifacts[(joblib Model Artifact)]
    strategy[strategy]
    strategyInstance[strategy_instance]
    futureOrders[future_orders]

    user --> ui
    ui --> botsApi
    ui --> artifacts
    botsApi --> validation
    validation --> storage
    validation --> db
    db --> strategy
    db --> strategyInstance
    db --> futureOrders
```

## 8. Persistence Model

```mermaid
flowchart TD
    users[users]
    credentials[user_credentials]
    strategies[strategy]
    bots[strategy_instance]
    orders[future_orders]

    users --> credentials
    users --> bots
    users --> orders
    strategies --> bots
    bots --> orders
```

## Quick Reading Order

1. Start with "High-Level System".
2. Read "Frontend To API Flow" and "Backend Service Layer".
3. Read "Order Monitoring And Execution" to understand the automation engine.
4. Read "Crypto Feature Pipeline" if you need the model-based trading path.
5. Read "Persistence Model" last to understand the database state everything depends on.
