-- ============================================================
-- Full database schema (reflects production state)
-- Run this on a fresh database to recreate the exact structure
-- ============================================================

CREATE EXTENSION IF NOT EXISTS "uuid-ossp";


-- -----------------------------------------------
-- TABLE: users
-- -----------------------------------------------
CREATE TABLE IF NOT EXISTS users (
    id                  VARCHAR(255)  NOT NULL,
    email               VARCHAR(255)  NOT NULL,
    password_hash       TEXT          NOT NULL,
    wallet_address      VARCHAR(42)   NOT NULL,
    username            VARCHAR(100)  NULL,
    is_active           INTEGER       NOT NULL DEFAULT 1,
    email_verified      INTEGER       NOT NULL DEFAULT 0,
    created_at          TIMESTAMP     NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at          TIMESTAMP     NOT NULL DEFAULT CURRENT_TIMESTAMP,
    last_login          TIMESTAMP     NULL,
    CONSTRAINT users_pkey               PRIMARY KEY (id),
    CONSTRAINT users_email_key          UNIQUE (email),
    CONSTRAINT users_wallet_address_key UNIQUE (wallet_address)
);

CREATE INDEX IF NOT EXISTS idx_users_email          ON users (email);
CREATE INDEX IF NOT EXISTS idx_users_wallet_address ON users (wallet_address);
CREATE INDEX IF NOT EXISTS idx_users_is_active      ON users (is_active);


-- -----------------------------------------------
-- TABLE: user_credentials
-- -----------------------------------------------
CREATE TABLE IF NOT EXISTS user_credentials (
    id                       VARCHAR(255) NOT NULL,
    user_id                  VARCHAR(255) NOT NULL,
    encrypted_private_key    TEXT         NOT NULL,
    encrypted_api_key        TEXT         NOT NULL,
    encrypted_api_secret     TEXT         NOT NULL,
    encrypted_api_passphrase TEXT         NOT NULL,
    funder_address           VARCHAR(42)  NULL,
    signature_type           INTEGER      NOT NULL DEFAULT 2,
    encryption_iv            TEXT         NOT NULL,
    created_at               TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at               TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT user_credentials_pkey        PRIMARY KEY (id),
    CONSTRAINT user_credentials_user_id_key UNIQUE (user_id),
    CONSTRAINT fk_user_credentials_user     FOREIGN KEY (user_id)
        REFERENCES users (id) ON DELETE CASCADE
);


-- -----------------------------------------------
-- TABLE: strategy
-- Strategy templates / defaults (defined before strategy_instance because
-- strategy_instance references it)
-- -----------------------------------------------
CREATE TABLE IF NOT EXISTS strategy (
    strat_name              VARCHAR(255)  NOT NULL,
    default_low_bound       NUMERIC(10,6) NOT NULL DEFAULT 0,
    default_high_bound      NUMERIC(10,6) NOT NULL DEFAULT 1,
    default_monitor_interval INTEGER      NULL,
    default_create_dt       TIMESTAMP     NOT NULL DEFAULT CURRENT_TIMESTAMP,
    default_cutoff_interval INTEGER       NOT NULL DEFAULT 0,
    default_price_increase  NUMERIC(10,6) NOT NULL DEFAULT 0,
    default_trigger_decrease NUMERIC(10,6) NOT NULL DEFAULT 0,
    default_trigger_price   NUMERIC(20,8) NULL,
    default_order_size_usdc NUMERIC(20,8) NULL,
    user_id                 VARCHAR(255)  NULL,
    title                   VARCHAR(255)  NULL,
    description             TEXT          NULL,
    strat_id                VARCHAR(255)  NOT NULL DEFAULT gen_random_uuid()::TEXT,
    artifact_storage_key    TEXT          NULL,
    default_stop_loss       NUMERIC(20,8) NULL,
    default_acceleration_horizon_seconds INTEGER NULL,
    default_min_acceleration_cents_per_s2 NUMERIC(20,8) NULL,
    CONSTRAINT strategy_pkey PRIMARY KEY (strat_id),
    CONSTRAINT fk_strategy_user FOREIGN KEY (user_id)
        REFERENCES users (id)
);


-- -----------------------------------------------
-- TABLE: strategy_instance
-- (defined after strategy to preserve the current table creation order)
-- -----------------------------------------------
CREATE TABLE IF NOT EXISTS strategy_instance (
    strat_instance_id VARCHAR(255)  NOT NULL DEFAULT gen_random_uuid()::TEXT,
    user_id           VARCHAR(255)  NOT NULL,
    strat_name        VARCHAR(255)  NOT NULL,
    low_bound         NUMERIC(10,6) NOT NULL DEFAULT 0,
    high_bound        NUMERIC(10,6) NOT NULL DEFAULT 1,
    monitor_interval  INTEGER       NULL,
    start_dt          TIMESTAMP     NULL DEFAULT CURRENT_TIMESTAMP,
    expire_dt         TIMESTAMP     NULL,
    create_dt         TIMESTAMP     NOT NULL DEFAULT CURRENT_TIMESTAMP,
    cutoff_interval   INTEGER       NOT NULL DEFAULT 0,
    price_increase    NUMERIC(10,6) NOT NULL DEFAULT 0,
    trigger_decrease  NUMERIC(10,6) NOT NULL DEFAULT 0,
    trigger_price     NUMERIC(20,8) NULL,
    order_size_usdc   NUMERIC(20,8) NULL,
    is_active         INTEGER       NOT NULL DEFAULT 1,
    stop_loss         NUMERIC(20,8) NULL,
    strat_pnl         NUMERIC(20,8) NULL,
    acceleration_horizon_seconds INTEGER NULL,
    min_acceleration_cents_per_s2 NUMERIC(20,8) NULL,
    updown_parameters JSONB         NULL,
    live_trading      BOOLEAN       NOT NULL DEFAULT FALSE,
    CONSTRAINT strategy_instance_pkey         PRIMARY KEY (strat_instance_id),
    CONSTRAINT fk_strategy_instance_user      FOREIGN KEY (user_id)
        REFERENCES users (id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_strategy_instance_user_id    ON strategy_instance (user_id);
CREATE INDEX IF NOT EXISTS idx_strategy_instance_strat_name ON strategy_instance (strat_name);


-- -----------------------------------------------
-- TABLE: future_orders
-- -----------------------------------------------
CREATE TABLE IF NOT EXISTS future_orders (
    id                     VARCHAR(255)  NOT NULL,
    user_id                VARCHAR(255)  NOT NULL,
    token_id               VARCHAR(255)  NOT NULL,
    condition_id           VARCHAR(255)  NULL,
    market_slug            VARCHAR(255)  NULL,
    market_title           TEXT          NULL,
    side                   VARCHAR(10)   NOT NULL,
    outcome                VARCHAR(50)   NULL,
    trigger_price          NUMERIC(10,6) NOT NULL,
    trigger_condition      VARCHAR(20)   NOT NULL DEFAULT 'above',
    order_size_usdc        NUMERIC(15,2) NOT NULL,
    order_type             VARCHAR(20)   NOT NULL DEFAULT 'market',
    limit_price            NUMERIC(10,6) NULL,
    is_active              INTEGER       NOT NULL DEFAULT 1,
    status                 VARCHAR(50)   NOT NULL DEFAULT 'pending',
    triggered_at           TIMESTAMP     NULL,
    triggered_price        NUMERIC(10,6) NULL,
    order_id               VARCHAR(255)  NULL,
    trade_hash             VARCHAR(66)   NULL,
    expires_at             TIMESTAMP     NULL,
    current_price_snapshot NUMERIC(10,6) NULL,
    initial_eligible       BOOLEAN       NULL,
    last_price_check_at    TIMESTAMP     NULL,
    check_interval_seconds INTEGER       NOT NULL DEFAULT 10,
    created_at             TIMESTAMP     NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at             TIMESTAMP     NOT NULL DEFAULT CURRENT_TIMESTAMP,
    monitor_interval       INTEGER       NULL,
    high_bound             NUMERIC(10,6) NOT NULL DEFAULT 1,
    low_bound              NUMERIC(10,6) NOT NULL DEFAULT 0,
    label                  TEXT          NULL,
    strat_id               VARCHAR(255)  NULL,
    strat_name             VARCHAR(255)  NULL,
    cutoff_interval        INTEGER       NOT NULL DEFAULT 0,
    pnl                    NUMERIC(15,6) NULL,
    settled_at             TIMESTAMPTZ   NULL,
    settlement_time_estimated BOOLEAN    NOT NULL DEFAULT FALSE,
    taking_amount          NUMERIC(15,6) NULL,
    making_amount          NUMERIC(15,6) NULL,
    fee_usdc               NUMERIC(15,6) NULL,  -- taker fee (paper and live) included in making_amount
    rebate_usdc            NUMERIC(15,6) NULL,  -- paper maker rebate taken off making_amount
    liquidity              VARCHAR(5)    NULL,  -- 'maker' (resting order) or 'taker'
    fill_time_source       VARCHAR(32)   NULL,  -- first paper fill, first observed live match, or booking
    polymarket_order_id    VARCHAR(255)  NULL,
    acceleration_horizon_seconds INTEGER NULL,
    min_acceleration_cents_per_s2 NUMERIC(20,8) NULL,
    is_rescue              BOOLEAN       NOT NULL DEFAULT FALSE,
    updown_parameters      JSONB         NULL,
    CONSTRAINT future_orders_pkey                  PRIMARY KEY (id),
    CONSTRAINT fk_future_orders_user               FOREIGN KEY (user_id)
        REFERENCES users (id) ON DELETE CASCADE,
    CONSTRAINT fk_future_orders_strategy_instance  FOREIGN KEY (strat_id)
        REFERENCES strategy_instance (strat_instance_id) ON DELETE CASCADE,
    CONSTRAINT chk_future_orders_side              CHECK (side IN ('BUY', 'SELL')),
    CONSTRAINT chk_future_orders_trigger_condition CHECK (trigger_condition IN ('above', 'below')),
    CONSTRAINT chk_future_orders_order_type        CHECK (order_type IN ('market', 'limit'))
);

CREATE INDEX IF NOT EXISTS idx_future_orders_user_id       ON future_orders (user_id);
CREATE INDEX IF NOT EXISTS idx_future_orders_is_active     ON future_orders (is_active);
CREATE INDEX IF NOT EXISTS idx_future_orders_status        ON future_orders (status);
CREATE INDEX IF NOT EXISTS idx_future_orders_token_id      ON future_orders (token_id);
CREATE INDEX IF NOT EXISTS idx_future_orders_trigger_price ON future_orders (trigger_price);
CREATE INDEX IF NOT EXISTS idx_future_orders_expires_at    ON future_orders (expires_at);
CREATE INDEX IF NOT EXISTS idx_future_orders_active_status ON future_orders (is_active, status, trigger_price);
CREATE INDEX IF NOT EXISTS idx_future_orders_strat_id      ON future_orders (strat_id);
CREATE INDEX IF NOT EXISTS idx_future_orders_settlement_history
ON future_orders (strat_id, user_id, settled_at)
WHERE status = 'filled' AND pnl IS NOT NULL;


-- -----------------------------------------------
-- TRIGGERS: automatic timestamps (the worker's expiry job deletes ended rows; migration 046)
-- -----------------------------------------------
CREATE OR REPLACE FUNCTION update_updated_at_column()
RETURNS TRIGGER AS $$
BEGIN
    NEW.updated_at = CURRENT_TIMESTAMP;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER update_users_updated_at
BEFORE UPDATE ON users
FOR EACH ROW
EXECUTE FUNCTION update_updated_at_column();

CREATE TRIGGER update_user_credentials_updated_at
BEFORE UPDATE ON user_credentials
FOR EACH ROW
EXECUTE FUNCTION update_updated_at_column();

CREATE TRIGGER update_future_orders_updated_at
BEFORE UPDATE ON future_orders
FOR EACH ROW
EXECUTE FUNCTION update_updated_at_column();



-- -----------------------------------------------
-- TRIGGER: roll up future_orders.pnl into strategy_instance.strat_pnl
-- -----------------------------------------------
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

CREATE TRIGGER trg_stamp_future_order_settlement
BEFORE UPDATE OF pnl ON future_orders
FOR EACH ROW EXECUTE FUNCTION stamp_future_order_settlement();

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
AFTER UPDATE OF pnl, status, strat_id
ON future_orders
FOR EACH ROW
EXECUTE FUNCTION update_strategy_instance_pnl();



-- -----------------------------------------------
-- TABLE COMMENTS
-- -----------------------------------------------
COMMENT ON TABLE users IS 'User accounts with email and wallet address authentication';
COMMENT ON TABLE user_credentials IS 'Encrypted Polymarket API credentials (AES-256-GCM)';
COMMENT ON TABLE future_orders IS 'Orders that execute when price reaches target (momentum catching)';


-- -----------------------------------------------
-- TABLE AND TRIGGER: strategy_instance audit history
-- -----------------------------------------------
CREATE TABLE IF NOT EXISTS strategy_instance_audit (
    audit_id          BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    strat_instance_id VARCHAR(255) NOT NULL,
    changed_at        TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    operation         TEXT NOT NULL CHECK (operation IN ('INSERT', 'UPDATE', 'DELETE')),
    old_data          JSONB,
    new_data          JSONB,
    actor_id          TEXT,
    source            TEXT NOT NULL,
    db_user           NAME NOT NULL DEFAULT session_user
);

CREATE INDEX IF NOT EXISTS idx_strategy_instance_audit_newest
ON strategy_instance_audit (strat_instance_id, changed_at DESC, audit_id DESC);

CREATE OR REPLACE FUNCTION audit_strategy_instance()
RETURNS TRIGGER AS $$
BEGIN
    IF TG_OP = 'UPDATE' AND OLD IS NOT DISTINCT FROM NEW THEN
        RETURN NULL;
    END IF;

    INSERT INTO strategy_instance_audit (
        strat_instance_id, operation, old_data, new_data, actor_id, source
    ) VALUES (
        CASE WHEN TG_OP = 'DELETE' THEN OLD.strat_instance_id ELSE NEW.strat_instance_id END,
        TG_OP,
        CASE WHEN TG_OP = 'INSERT' THEN NULL ELSE to_jsonb(OLD) END,
        CASE WHEN TG_OP = 'DELETE' THEN NULL ELSE to_jsonb(NEW) END,
        NULLIF(current_setting('app.audit_actor_id', true), ''),
        COALESCE(
            NULLIF(current_setting('app.audit_source', true), ''),
            NULLIF(current_setting('application_name', true), ''),
            'database'
        )
    );

    RETURN NULL;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_strategy_instance_audit ON strategy_instance;
CREATE TRIGGER trg_strategy_instance_audit
AFTER INSERT OR UPDATE OR DELETE ON strategy_instance
FOR EACH ROW EXECUTE FUNCTION audit_strategy_instance();
