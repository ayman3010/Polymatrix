-- Migration 005: store shared object-storage key for uploaded model artifacts

ALTER TABLE strategy
ADD COLUMN IF NOT EXISTS artifact_storage_key TEXT NULL;
