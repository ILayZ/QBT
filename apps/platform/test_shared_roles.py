"""Shared role lifecycle on disposable PostgreSQL (no external services)."""

import json
import os
import secrets
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg import sql
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row

import api
import object_storage as storage
from migrate_shared_db import migrate
from rule_draft_budget import DraftBudget, finish, reserve
from shared import LOCAL_PROJECT_ID, connect, initialize_runtime, require_disabled_bootstrap_login
from test_migrations import scratch_database

pytestmark = pytest.mark.db
PLATFORM = Path(__file__).resolve().parent
ROLES = ("qbt_migrator", "qbt_api", "qbt_worker", "qbt_maintenance")


def env_for(dsn, **extra):
    return {"DATABASE_URL": dsn, "QBT_DB_SCHEMA_MODE": "verify", **extra}


def postgres_as(dsn):
    return patch.dict(os.environ, env_for(dsn))


def cannot_run(db, statement):
    with pytest.raises(psycopg.errors.InsufficientPrivilege), db.transaction():
        db.execute(statement)


def account(dsn, owner=False):
    args = [sys.executable, str(PLATFORM / "manage_projects.py")]
    env = {**os.environ, **env_for(dsn)}
    result = subprocess.run([*args, "create-account"], env=env, timeout=15, check=True, capture_output=True)
    created = json.loads(result.stdout)
    if owner:
        subprocess.run([*args, "bootstrap-owner", created["account_id"]], env=env, timeout=15, check=True,
                       capture_output=True)
    return created["account_id"], created["token"]


def grant_state(db):
    return tuple(db.execute("""
        SELECT has_table_privilege('qbt_worker', 'public.qbt_datasets', 'DELETE') AS stale_table,
               has_column_privilege('qbt_worker', 'public.qbt_runs', 'options', 'UPDATE') AS stale_column,
               has_column_privilege('qbt_worker', 'public.qbt_runs', 'state', 'UPDATE') AS retained_column,
               has_table_privilege('qbt_worker', 'public.unmanaged_report', 'SELECT') AS unmanaged_table
    """).fetchone().values())


def check_grant_reconciliation():
    with connect() as db:
        db.execute("""
            CREATE TABLE public.unmanaged_report (id integer);
            GRANT SELECT ON public.unmanaged_report TO qbt_worker;
            GRANT DELETE ON qbt_datasets TO qbt_worker;
            GRANT UPDATE (options) ON qbt_runs TO qbt_worker;
        """)
        assert grant_state(db) == (True, True, True, True)
    with patch("migrate_shared_db.GRANTS", "SELECT 1 / 0"), pytest.raises(psycopg.errors.DivisionByZero):
        migrate()
    with connect() as db:
        assert grant_state(db) == (True, True, True, True)  # revokes rolled back
    migrate()
    with connect() as db:
        assert grant_state(db) == (False, False, True, True)


def test_scoped_roles_detect_bootstrap_login_and_existing_session():
    dsn = os.environ.get("DATABASE_URL")
    if not dsn:
        pytest.skip("Set DATABASE_URL to a disposable PostgreSQL instance")
    names = ("qbt", "qbt_api", "qbt_worker")
    with psycopg.connect(dsn, autocommit=True) as db:
        if not db.execute("SELECT rolsuper FROM pg_roles WHERE rolname = current_user").fetchone()[0]:
            pytest.skip("Role provisioning test needs a disposable admin PostgreSQL instance")
        if db.execute("SELECT EXISTS (SELECT FROM pg_roles WHERE rolname = ANY(%s))", (list(names),)).fetchone()[0]:
            pytest.skip("Role test needs a disposable cluster without pre-existing bootstrap or service roles")
        created = []
        credentials = {}
        try:
            for name in names:
                password = secrets.token_urlsafe(24)
                db.execute(sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                    sql.Identifier(name), sql.Literal(password),
                ))
                created.append(name)
                credentials[name] = make_conninfo(dsn, user=name, password=password)

            def guard(*, should_fail):
                for role in names[1:]:
                    with psycopg.connect(credentials[role], row_factory=dict_row) as scoped:
                        assert not scoped.execute(
                            "SELECT pg_has_role(current_user, 'pg_read_all_stats', 'MEMBER') AS allowed",
                        ).fetchone()["allowed"]
                        if should_fail:
                            with pytest.raises(RuntimeError, match="requires the bootstrap PostgreSQL role"):
                                require_disabled_bootstrap_login(scoped)
                        else:
                            require_disabled_bootstrap_login(scoped)

            guard(should_fail=True)
            with psycopg.connect(credentials["qbt"]) as old_session:
                db.execute("ALTER ROLE qbt NOLOGIN")
                assert old_session.execute("SELECT current_user").fetchone()[0] == "qbt"
                guard(should_fail=True)
            guard(should_fail=False)
        finally:
            for name in reversed(created):
                db.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(name)))


@pytest.mark.parametrize("old_fixture", [None, "pre_project.sql"], ids=["fresh", "upgrade"])
def test_shared_database_role_lifecycle(old_fixture):
    root_dsn = os.environ.get("DATABASE_URL")
    if not root_dsn:
        pytest.skip("Set DATABASE_URL to a disposable PostgreSQL instance")
    with psycopg.connect(root_dsn, autocommit=True) as db:
        if not db.execute("SELECT rolsuper FROM pg_roles WHERE rolname = current_user").fetchone()[0]:
            pytest.skip("Role provisioning test needs a disposable admin PostgreSQL instance")
    with scratch_database(old_fixture):
        admin = os.environ["DATABASE_URL"]
        history = uuid4()
        if old_fixture:
            with connect() as db:
                db.execute("INSERT INTO qbt_datasets (id, csv) VALUES ('old-input', %s)", (b"old-input",))
                db.execute("INSERT INTO qbt_runs (id, dataset, options, build, state) "
                           "VALUES (%s, 'old-input', '{}', 'old-build', 'succeeded')", (history,))
                db.execute("INSERT INTO qbt_artifacts VALUES (%s, 'report.html', %s)", (history, b"old-report"))
        with connect() as db:
            db.execute((PLATFORM / "provision_shared_roles.sql").read_text())
        try:
            dsns = {}
            with connect() as db:
                for role in ROLES:
                    password = secrets.token_urlsafe(24)
                    db.execute(sql.SQL("ALTER ROLE {} PASSWORD {}").format(sql.Identifier(role), sql.Literal(password)))
                    dsns[role] = make_conninfo(admin, user=role, password=password)

            with postgres_as(admin), pytest.raises(RuntimeError, match="Expected PostgreSQL role qbt_api"):
                initialize_runtime("qbt_api")
            with postgres_as(dsns["qbt_api"]), pytest.raises(RuntimeError, match="schema is missing"):
                initialize_runtime("qbt_api")

            with postgres_as(dsns["qbt_migrator"]):
                migrate()
                with connect() as db:
                    ledger = "SELECT version, applied_at FROM qbt_schema_migrations ORDER BY version"
                    before = db.execute(ledger).fetchall()
                check_grant_reconciliation()  # repeats migration and preserves applied_at
                with connect() as db:
                    assert db.execute(ledger).fetchall() == before
                    db.execute("INSERT INTO qbt_schema_migrations VALUES (999, 'future')")
                with pytest.raises(RuntimeError, match="unknown to this build"):
                    migrate()

            with postgres_as(dsns["qbt_worker"]), pytest.raises(RuntimeError, match="does not match"):
                initialize_runtime("qbt_worker")
            with postgres_as(dsns["qbt_migrator"]), connect() as db:
                db.execute("DELETE FROM qbt_schema_migrations WHERE version=999")
                namespace = storage.namespace(db)
            for role in ROLES[1:]:
                with postgres_as(dsns[role]):
                    initialize_runtime(role)
                    with connect() as db:
                        # Bucket-backed input and artifact keys use this namespace.
                        assert storage.namespace(db) == namespace
                        cannot_run(db, "UPDATE qbt_object_namespace SET id = id")
                        cannot_run(db, "CREATE TABLE public.permission_probe (id integer)")
                        cannot_run(db, "CREATE TEMP TABLE permission_probe (id integer)")
                        cannot_run(db, "ALTER TABLE qbt_runs ADD COLUMN permission_probe integer")
                        cannot_run(db, "UPDATE qbt_schema_migrations SET name = 'not-allowed'")
                        assert not db.execute(
                            "SELECT pg_has_role(current_user, 'qbt_migrator', 'MEMBER') AS allowed",
                        ).fetchone()["allowed"]
            with postgres_as(dsns["qbt_api"]), connect() as db:
                cannot_run(db, "DELETE FROM qbt_runs")
                cannot_run(db, "UPDATE qbt_accounts SET token_digest = token_digest")
                cannot_run(db, "UPDATE qbt_datasets SET csv = csv")
                cannot_run(db, "UPDATE qbt_rule_draft_calls SET reserved_nano_usd = 1")
                cannot_run(db, "DELETE FROM qbt_rule_draft_calls")
            with postgres_as(dsns["qbt_api"]):
                draft_id = reserve(LOCAL_PROJECT_ID, DraftBudget(1000, 500, 100, 1, 1))
                finish(LOCAL_PROJECT_ID, draft_id, "observed", 30, 20, 10)
                with connect() as db:
                    row = db.execute("SELECT state, estimated_nano_usd FROM qbt_rule_draft_calls").fetchone()
                    assert row == {"state": "observed", "estimated_nano_usd": 30}
            with postgres_as(dsns["qbt_worker"]), connect() as db:
                cannot_run(db, "SELECT token_digest FROM qbt_accounts")
                cannot_run(db, "SELECT id FROM qbt_rule_draft_calls")
                cannot_run(db, "DELETE FROM qbt_artifacts")
                cannot_run(db, "UPDATE qbt_runs SET options = options")
            owner = account(dsns["qbt_maintenance"], owner=True)

            with patch.dict(os.environ, env_for(dsns["qbt_api"], QBT_SHARED_ACCESS="1",
                                                QBT_ALLOWED_HOSTS="testserver")), TestClient(api.app) as http:
                assert http.get("/readyz").status_code == 200
                assert http.get("/v1/projects", auth=owner).json()["projects"][0]["role"] == "owner"
                assert http.get("/capacity", auth=owner).status_code == 200
                project = {"project": str(LOCAL_PROJECT_ID)}
                if old_fixture:
                    assert http.get(f"/v1/runs/{history}/artifacts/report.html", params=project,
                                    auth=owner).content == b"old-report"
                headers = {"X-QBT-Request": "1", "Content-Type": "text/csv"}
                bars = (PLATFORM / "fixtures" / "hourly.csv").read_bytes()
                uploaded = http.post("/v1/datasets", params=project, content=bars, headers=headers, auth=owner)
                assert uploaded.status_code == 201, uploaded.text
                options = {"dataset": uploaded.json()["id"], "options": {"strategy": "DCA", "capital": 1000}}
                run = http.post("/v1/runs", params=project, auth=owner, headers={"X-QBT-Request": "1"}, json=options)
                assert run.status_code == 202, run.text
                path = f"/v1/runs/{run.json()['id']}"
                second = http.post("/v1/runs", params=project, auth=owner, headers={"X-QBT-Request": "1"}, json=options)
                assert second.status_code == 202, second.text
                cancelled = http.post(f"/v1/runs/{second.json()['id']}/cancel", params=project, auth=owner,
                                      headers={"X-QBT-Request": "1"})
                assert cancelled.status_code == 200 and cancelled.json()["state"] == "cancelled", cancelled.text
                worker_env = {**os.environ, **env_for(dsns["qbt_worker"]), "QBT_WORKER_TIMEOUT_SECONDS": "20"}
                with subprocess.Popen([sys.executable, str(PLATFORM / "worker.py")],
                                      env=worker_env, stderr=subprocess.PIPE, text=True) as worker:
                    try:
                        until = time.monotonic() + 25
                        while time.monotonic() < until:
                            status = http.get(path, params=project, auth=owner).json()
                            if status["state"] in {"succeeded", "failed", "cancelled"}:
                                assert status["state"] == "succeeded", status
                                break
                            assert worker.poll() is None, worker.stderr.read()
                            time.sleep(0.1)
                        else:
                            pytest.fail("worker did not finish in time")
                        for artifact in ("manifest.json", "summary.json", "orders.csv", "equity.json", "report.html"):
                            body = http.get(status["artifacts"][artifact], auth=owner)
                            assert body.status_code == 200 and body.content, (artifact, body.status_code)
                    finally:
                        worker.terminate()
                        try:
                            worker.communicate(timeout=5)
                        except subprocess.TimeoutExpired:
                            worker.kill()
                            worker.communicate(timeout=5)
        finally:
            # Drop role ACLs and owned objects *in the disposable database only*.
            with connect() as db:
                roles = sql.SQL(", ").join(map(sql.Identifier, ROLES))
                db.execute(sql.SQL("DROP OWNED BY {}").format(roles))
                db.execute(sql.SQL("DROP ROLE {}").format(roles))
