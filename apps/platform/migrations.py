"""Ordered schema migrations. Each version is recorded once; every step is idempotent for legacy databases."""

from collections.abc import Callable

import object_storage as storage

MIGRATION_LOCK = 5172601

CATALOG = """
    CREATE TABLE IF NOT EXISTS qbt_accounts (
        id uuid PRIMARY KEY,
        token_digest bytea NOT NULL CHECK (octet_length(token_digest) = 32)
    );
    CREATE TABLE IF NOT EXISTS qbt_projects (
        id uuid PRIMARY KEY,
        name text NOT NULL,
        owner_id uuid REFERENCES qbt_accounts(id),
        CHECK (owner_id IS NOT NULL OR id = '00000000-0000-0000-0000-000000000001')
    );
    CREATE TABLE IF NOT EXISTS qbt_project_members (
        project_id uuid NOT NULL REFERENCES qbt_projects(id),
        account_id uuid NOT NULL REFERENCES qbt_accounts(id),
        PRIMARY KEY (project_id, account_id)
    );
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
    INSERT INTO qbt_projects (id, name) VALUES ('00000000-0000-0000-0000-000000000001', 'Local')
        ON CONFLICT DO NOTHING;
"""

RUNS = """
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
        ADD COLUMN IF NOT EXISTS idempotency_key text;
    ALTER TABLE qbt_runs
        ADD COLUMN IF NOT EXISTS origin_run_id uuid REFERENCES qbt_runs(id),
        ADD COLUMN IF NOT EXISTS origin_kind text CHECK (origin_kind IN ('copy', 'repeat'));
    ALTER TABLE qbt_runs
        ADD COLUMN IF NOT EXISTS run_progress jsonb,
        ADD COLUMN IF NOT EXISTS first_started_at timestamptz,
        ADD COLUMN IF NOT EXISTS attempt_started_at timestamptz,
        ADD COLUMN IF NOT EXISTS finished_at timestamptz,
        ADD COLUMN IF NOT EXISTS error_class text;
    CREATE TABLE IF NOT EXISTS qbt_artifacts (
        run_id uuid NOT NULL REFERENCES qbt_runs(id),
        name text NOT NULL,
        content bytea NOT NULL,
        PRIMARY KEY (run_id, name)
    );
"""


def scope_projects(db):
    if db.execute("""
        SELECT 1 FROM pg_attribute
        WHERE attrelid = 'qbt_runs'::regclass AND attname = 'project_id' AND NOT attisdropped
    """).fetchone():
        return
    # Use a temporary constant default to backfill existing data, then require every new write to name its project.
    db.execute("""
        ALTER TABLE qbt_runs DROP CONSTRAINT qbt_runs_dataset_fkey;
        ALTER TABLE qbt_datasets
            ADD COLUMN project_id uuid NOT NULL DEFAULT '00000000-0000-0000-0000-000000000001'
                REFERENCES qbt_projects(id),
            DROP CONSTRAINT qbt_datasets_pkey,
            ADD PRIMARY KEY (project_id, id);
        ALTER TABLE qbt_runs
            ADD COLUMN project_id uuid NOT NULL DEFAULT '00000000-0000-0000-0000-000000000001',
            ADD FOREIGN KEY (project_id, dataset) REFERENCES qbt_datasets(project_id, id),
            DROP COLUMN IF EXISTS idempotency_scope;
        ALTER TABLE qbt_datasets ALTER COLUMN project_id DROP DEFAULT;
        ALTER TABLE qbt_runs ALTER COLUMN project_id DROP DEFAULT;
        DROP INDEX IF EXISTS qbt_runs_history;
        CREATE UNIQUE INDEX qbt_runs_idempotency ON qbt_runs (project_id, idempotency_key)
            WHERE idempotency_key IS NOT NULL;
        CREATE INDEX qbt_runs_history ON qbt_runs (project_id, created_at DESC, id DESC);
    """)


WORKERS = """
    CREATE TABLE IF NOT EXISTS qbt_workers (
        id uuid PRIMARY KEY,
        build text NOT NULL,
        last_seen timestamptz NOT NULL
    );
    CREATE INDEX IF NOT EXISTS qbt_workers_build_seen ON qbt_workers (build, last_seen);
"""

ACTIVE_RUN_QUOTA = """
    CREATE INDEX IF NOT EXISTS qbt_runs_active_project ON qbt_runs (project_id)
        WHERE state IN ('queued', 'running');
"""

DATASET_SOURCE = "ALTER TABLE qbt_datasets ADD COLUMN IF NOT EXISTS source jsonb;"

RUN_STATE_AND_CLAIM_INDEX = """
    ALTER TABLE qbt_runs ADD CONSTRAINT qbt_runs_state_check
        CHECK (state IN ('queued', 'running', 'succeeded', 'failed', 'cancelled')) NOT VALID;
    ALTER TABLE qbt_runs VALIDATE CONSTRAINT qbt_runs_state_check;
    CREATE INDEX IF NOT EXISTS qbt_runs_claim ON qbt_runs (build, created_at, id)
        WHERE state IN ('queued', 'running');
"""

SYNTHETIC_ORIGIN = """
    ALTER TABLE qbt_runs DROP CONSTRAINT IF EXISTS qbt_runs_origin_kind_check;
    ALTER TABLE qbt_runs ADD CONSTRAINT qbt_runs_origin_kind_check
        CHECK (origin_kind IN ('copy', 'repeat', 'synthetic')) NOT VALID;
    ALTER TABLE qbt_runs VALIDATE CONSTRAINT qbt_runs_origin_kind_check;
"""

RULE_DRAFT_SPEND = """
    CREATE TABLE IF NOT EXISTS qbt_rule_draft_calls (
        id uuid PRIMARY KEY,
        project_id uuid NOT NULL REFERENCES qbt_projects(id),
        reserved_at timestamptz NOT NULL,
        reserved_nano_usd bigint NOT NULL CHECK (reserved_nano_usd > 0),
        daily_limit_nano_usd bigint NOT NULL CHECK (daily_limit_nano_usd >= reserved_nano_usd),
        state text NOT NULL DEFAULT 'reserved'
            CHECK (state IN ('reserved', 'observed', 'failed', 'usage_unknown', 'overage')),
        estimated_nano_usd bigint CHECK (estimated_nano_usd >= 0),
        input_tokens bigint CHECK (input_tokens >= 0),
        output_tokens bigint CHECK (output_tokens >= 0),
        finished_at timestamptz,
        CHECK ((state = 'reserved') = (finished_at IS NULL)),
        CHECK ((estimated_nano_usd IS NOT NULL) = (input_tokens IS NOT NULL AND output_tokens IS NOT NULL)),
        CHECK (state <> 'observed' OR estimated_nano_usd IS NOT NULL),
        CHECK (state <> 'overage' OR input_tokens IS NOT NULL OR output_tokens IS NOT NULL),
        CHECK (state IN ('observed', 'overage') OR (input_tokens IS NULL AND output_tokens IS NULL))
    );
    CREATE INDEX IF NOT EXISTS qbt_rule_draft_calls_project_time
        ON qbt_rule_draft_calls (project_id, reserved_at);
"""


MIGRATIONS: tuple[tuple[int, str, str | Callable], ...] = (
    (1, "catalog", CATALOG),
    (2, "runs", RUNS),
    (3, "project_scoping", scope_projects),
    (4, "object_storage", storage.initialize_storage),
    (5, "workers", WORKERS),
    (6, "active_run_quota", ACTIVE_RUN_QUOTA),
    (7, "dataset_source", DATASET_SOURCE),
    (8, "run_state_and_claim_index", RUN_STATE_AND_CLAIM_INDEX),
    (9, "synthetic_origin", SYNTHETIC_ORIGIN),
    (10, "rule_draft_spend", RULE_DRAFT_SPEND),
)


def apply_migrations(db, *, reject_newer=False):
    # Serialize all API and worker starts before reading or changing the schema.
    db.execute("SELECT pg_advisory_xact_lock(%s)", (MIGRATION_LOCK,))
    db.execute("""
        CREATE TABLE IF NOT EXISTS qbt_schema_migrations (
            version integer PRIMARY KEY,
            name text NOT NULL,
            applied_at timestamptz NOT NULL DEFAULT now()
        )
    """)
    applied = {row["version"] for row in db.execute("SELECT version FROM qbt_schema_migrations")}
    if reject_newer and not applied.issubset({version for version, _, _ in MIGRATIONS}):
        raise RuntimeError("Database contains migrations unknown to this build")
    for version, name, step in MIGRATIONS:
        if version in applied:
            continue
        if isinstance(step, str):
            db.execute(step)
        else:
            step(db)
        db.execute("INSERT INTO qbt_schema_migrations (version, name) VALUES (%s, %s)", (version, name))
