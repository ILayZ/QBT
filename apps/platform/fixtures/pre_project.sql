-- Schema at 5240967, immediately before project isolation.
CREATE TABLE IF NOT EXISTS qbt_datasets (
    id text PRIMARY KEY,
    csv bytea NOT NULL
);
ALTER TABLE qbt_datasets
    ADD COLUMN IF NOT EXISTS format text NOT NULL DEFAULT 'csv'
        CHECK (format IN ('csv', 'parquet')),
    ADD COLUMN IF NOT EXISTS symbol text,
    ADD COLUMN IF NOT EXISTS quote_currency text,
    ADD COLUMN IF NOT EXISTS validation jsonb;
CREATE TABLE IF NOT EXISTS qbt_runs (
    id uuid PRIMARY KEY,
    dataset text NOT NULL REFERENCES qbt_datasets(id),
    options jsonb NOT NULL,
    build text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    state text NOT NULL DEFAULT 'queued',
    attempt uuid,
    attempts integer NOT NULL DEFAULT 0,
    expires_at timestamptz,
    error text
);
ALTER TABLE qbt_runs
    ADD COLUMN IF NOT EXISTS resolved_spec jsonb,
    ADD COLUMN IF NOT EXISTS request_options jsonb,
    ADD COLUMN IF NOT EXISTS idempotency_scope text,
    ADD COLUMN IF NOT EXISTS idempotency_key text;
CREATE UNIQUE INDEX IF NOT EXISTS qbt_runs_idempotency
    ON qbt_runs (idempotency_scope, idempotency_key);
CREATE INDEX IF NOT EXISTS qbt_runs_history ON qbt_runs (created_at DESC, id DESC);
CREATE TABLE IF NOT EXISTS qbt_artifacts (
    run_id uuid NOT NULL REFERENCES qbt_runs(id),
    name text NOT NULL,
    content bytea NOT NULL,
    PRIMARY KEY (run_id, name)
);
