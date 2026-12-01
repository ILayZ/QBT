import hashlib
import json
import os
from pathlib import Path
from uuid import UUID

import psycopg
from psycopg.rows import dict_row

from object_storage import initialize_storage

BINARY = Path(os.environ.get("QBT_BINARY", "target/release/qbt")).resolve()
LOCAL_PROJECT_ID = UUID("00000000-0000-0000-0000-000000000001")
ARTIFACTS = {
    "report.html": "text/html",
    "orders.csv": "text/csv",
    "summary.json": "application/json",
    "equity.json": "application/json",
    "manifest.json": "application/json",
}


def build_id():
    with BINARY.open("rb") as binary:
        return hashlib.file_digest(binary, "sha256").hexdigest()


def connect(**kwargs):
    return psycopg.connect(os.environ["DATABASE_URL"], row_factory=dict_row, **kwargs)


def initialize():
    with connect() as db:
        # API and worker may start together on a new database.
        db.execute("SELECT pg_advisory_xact_lock(5172601)")
        db.execute("""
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
            )
        """)
        db.execute("INSERT INTO qbt_projects (id, name) VALUES (%s, 'Local') ON CONFLICT DO NOTHING",
                   (LOCAL_PROJECT_ID,))
        if not db.execute("""
            SELECT 1 FROM pg_attribute
            WHERE attrelid = 'qbt_runs'::regclass AND attname = 'project_id' AND NOT attisdropped
        """).fetchone():
            # The schema starts with one catalog. Use a temporary constant default to
            # backfill existing data, then require every new write to name its project.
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
        db.execute("""
            CREATE TABLE IF NOT EXISTS qbt_workers (
                id uuid PRIMARY KEY,
                build text NOT NULL,
                last_seen timestamptz NOT NULL
            );
            CREATE INDEX IF NOT EXISTS qbt_workers_build_seen ON qbt_workers (build, last_seen)
        """)
        initialize_storage(db)


def option_flags(options, work):
    options = options.copy()
    rule = options.pop("rule", None)
    params = options.pop("params", {})
    if rule is not None:
        path = work / "rule.json"
        path.write_text(json.dumps(rule))
        options["strategy"] = "@" + str(path)
    flags = []
    for name, value in options.items():
        flag = "--" + name.replace("_", "-")
        if isinstance(value, bool):
            if value:
                flags.append(flag)
        elif value is not None:
            flags.extend((flag, str(value)))
    for name, value in params.items():
        flags.extend(("--param", f"{name}={value}"))
    return flags
