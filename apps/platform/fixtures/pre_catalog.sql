-- Platform schema from d45638d, before the dataset catalog and frozen submissions.
CREATE TABLE IF NOT EXISTS qbt_datasets (
    id text PRIMARY KEY,
    csv bytea NOT NULL
);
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
CREATE TABLE IF NOT EXISTS qbt_artifacts (
    run_id uuid NOT NULL REFERENCES qbt_runs(id),
    name text NOT NULL,
    content bytea NOT NULL,
    PRIMARY KEY (run_id, name)
);
