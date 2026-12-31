-- Live CryptoUpDownV2 settings, order state, and global catalogue entries.

ALTER TABLE strategy
    ADD COLUMN IF NOT EXISTS default_acceleration_horizon_seconds INTEGER NULL,
    ADD COLUMN IF NOT EXISTS default_min_acceleration_cents_per_s2 NUMERIC(20,8) NULL;

ALTER TABLE strategy_instance
    ADD COLUMN IF NOT EXISTS acceleration_horizon_seconds INTEGER NULL,
    ADD COLUMN IF NOT EXISTS min_acceleration_cents_per_s2 NUMERIC(20,8) NULL;

ALTER TABLE future_orders
    ADD COLUMN IF NOT EXISTS acceleration_horizon_seconds INTEGER NULL,
    ADD COLUMN IF NOT EXISTS min_acceleration_cents_per_s2 NUMERIC(20,8) NULL,
    ADD COLUMN IF NOT EXISTS is_rescue BOOLEAN NOT NULL DEFAULT FALSE;

INSERT INTO strategy (
    strat_name,
    default_low_bound,
    default_high_bound,
    default_monitor_interval,
    default_cutoff_interval,
    default_price_increase,
    default_trigger_decrease,
    default_trigger_price,
    default_order_size_usdc,
    user_id,
    title,
    description,
    artifact_storage_key,
    default_stop_loss,
    default_acceleration_horizon_seconds,
    default_min_acceleration_cents_per_s2
)
SELECT
    REPLACE(source.strat_name, '_crypto_updown_', '_crypto_updown_v2_'),
    0,
    0.70,
    30,
    source.default_cutoff_interval,
    source.default_price_increase,
    source.default_trigger_decrease,
    0.85,
    5,
    NULL,
    'UpDownV2 — ' || COALESCE(NULLIF(source.title, ''), source.strat_name),
    'Incoming midpoint acceleration gates the initial purchase only; the rescue bypasses the movement gate. Requires spread below 5 cents.',
    source.artifact_storage_key,
    source.default_stop_loss,
    6,
    0
FROM strategy AS source
WHERE source.user_id IS NULL
  AND source.strat_name LIKE '%\_crypto\_updown\_%' ESCAPE '\'
  AND source.strat_name NOT LIKE '%\_crypto\_updown\_v2\_%' ESCAPE '\'
  AND NOT EXISTS (
      SELECT 1
      FROM strategy AS existing
      WHERE existing.user_id IS NULL
        AND existing.strat_name = REPLACE(
            source.strat_name,
            '_crypto_updown_',
            '_crypto_updown_v2_'
        )
  );
