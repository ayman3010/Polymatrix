BEGIN;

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

COMMIT;
