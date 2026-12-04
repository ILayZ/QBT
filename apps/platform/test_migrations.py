"""Migration checks on isolated PostgreSQL databases: fixtures, repeat runs, and concurrent starts."""

import os
import threading
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

from migrations import MIGRATIONS
from shared import LOCAL_PROJECT_ID, connect, initialize

pytestmark = pytest.mark.db

FIXTURES = Path(__file__).resolve().parent / "fixtures"

SCHEMA_QUERIES = {
    "columns": """
        SELECT table_name, column_name, data_type, udt_name, is_nullable, column_default
        FROM information_schema.columns
        WHERE table_schema = current_schema() AND starts_with(table_name, 'qbt_')
        ORDER BY 1, 2
    """,
    "constraints": """
        SELECT t.relname AS table_name, c.conname, c.contype, pg_get_constraintdef(c.oid) AS definition
        FROM pg_constraint c JOIN pg_class t ON t.oid = c.conrelid
        JOIN pg_namespace n ON n.oid = t.relnamespace
        WHERE n.nspname = current_schema() AND starts_with(t.relname, 'qbt_')
        ORDER BY 1, 2
    """,
    "indexes": """
        SELECT tablename, indexname, indexdef FROM pg_indexes
        WHERE schemaname = current_schema() AND starts_with(tablename, 'qbt_')
        ORDER BY 1, 2
    """,
}
MIGRATION_ROWS = "SELECT version, name FROM qbt_schema_migrations ORDER BY version"


@contextmanager
def scratch_database(fixture=None):
    dsn = os.environ["DATABASE_URL"]
    name = "qbt_00e_migrations_" + uuid4().hex
    with psycopg.connect(dsn, autocommit=True) as control:
        control.execute(sql.SQL("CREATE DATABASE {} TEMPLATE template0").format(sql.Identifier(name)))
        try:
            with patch.dict(os.environ, {"DATABASE_URL": make_conninfo(dsn, dbname=name)}):
                if fixture is not None:
                    with connect() as db:
                        db.execute((FIXTURES / fixture).read_text())
                yield
        finally:
            control.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))


def snapshot():
    with connect() as db:
        result = {key: [tuple(row.values()) for row in db.execute(query).fetchall()]
                  for key, query in SCHEMA_QUERIES.items()}
        result["migrations"] = [tuple(row.values()) for row in db.execute(MIGRATION_ROWS).fetchall()]
    return result


def applied_at():
    with connect() as db:
        return db.execute("SELECT version, applied_at FROM qbt_schema_migrations ORDER BY version").fetchall()


def check_claim_schema(db):
    db.execute("INSERT INTO qbt_datasets (project_id, id, csv) VALUES (%s, 'claim-test', %s)",
               (LOCAL_PROJECT_ID, b"test"))
    try:
        with db.transaction():
            db.execute("""
                INSERT INTO qbt_runs (id, project_id, dataset, options, build, state)
                VALUES (gen_random_uuid(), %s, 'claim-test', '{}', 'test', 'bogus')
            """, (LOCAL_PROJECT_ID,))
    except psycopg.errors.CheckViolation as exc:
        assert exc.diag.constraint_name == "qbt_runs_state_check"
    else:
        raise AssertionError("Unknown run state accepted")

    db.execute("""
        INSERT INTO qbt_runs (id, project_id, dataset, options, build, state)
        SELECT gen_random_uuid(), %s, 'claim-test', '{}', 'test',
               CASE WHEN i <= 10000 THEN 'succeeded' ELSE 'queued' END
        FROM generate_series(1, 10010) AS i
    """, (LOCAL_PROJECT_ID,))
    db.execute("ANALYZE qbt_runs")
    plan = db.execute("""
        EXPLAIN SELECT id FROM qbt_runs
        WHERE build = 'test' AND attempts < 3
          AND (state = 'queued' OR (state = 'running' AND expires_at <= clock_timestamp()))
        ORDER BY created_at, id LIMIT 1 FOR UPDATE SKIP LOCKED
    """).fetchall()
    assert any("qbt_runs_claim" in row["QUERY PLAN"] for row in plan), plan


def migrate(fixture=None):
    with scratch_database(fixture):
        initialize()
        with connect() as db:
            check_claim_schema(db)
        return snapshot()


def main():
    expected_rows = [(version, name) for version, name, _ in MIGRATIONS]
    assert (8, "run_state_and_claim_index") in expected_rows
    fresh = migrate()
    assert fresh["migrations"] == expected_rows, fresh["migrations"]
    for fixture in ("pre_catalog.sql", "pre_project.sql"):
        upgraded = migrate(fixture)
        for key in fresh:
            assert upgraded[key] == fresh[key], (fixture, key)
    print("Fresh, pre-catalog and pre-project databases migrate to the same schema")

    with scratch_database():
        initialize()
        before = snapshot()
        timestamps = applied_at()
        initialize()
        assert snapshot() == before
        assert applied_at() == timestamps
    print("Repeated initialize() is a no-op")

    with scratch_database():
        start = threading.Barrier(4)
        errors = []

        def start_service():
            start.wait()
            try:
                initialize()
            except Exception as exc:
                errors.append(exc)

        workers = [threading.Thread(target=start_service) for _ in range(4)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join()
        assert not errors, errors
        assert snapshot() == fresh
    print("Concurrent initialize() calls succeed")


def test_platform_migrations():
    main()


if __name__ == "__main__":
    main()
