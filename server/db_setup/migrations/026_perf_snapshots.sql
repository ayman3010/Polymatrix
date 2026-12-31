-- 5-minute performance snapshots of the trading box (deploy/box/perf_collector.py), for the Bots page.
CREATE TABLE IF NOT EXISTS perf_snapshots (
    bucket_end TIMESTAMPTZ PRIMARY KEY,
    data JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
