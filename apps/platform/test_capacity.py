"""Private execution-capacity signal and the synthetic run marker."""

import hashlib
import secrets
from uuid import uuid4

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.types.json import Jsonb

import api
from shared import LOCAL_PROJECT_ID, connect, initialize
from test_migrations import scratch_database
from worker import claim

pytestmark = pytest.mark.db

DATASET = hashlib.sha256(b"capacity-test").hexdigest()
TOLERANCE_SECONDS = 5


def capacity_client(monkeypatch):
    monkeypatch.setenv("QBT_ALLOWED_HOSTS", "testserver")
    return TestClient(api.app)


def seed_dataset():
    with connect() as db:
        db.execute("INSERT INTO qbt_datasets (project_id, id, csv) VALUES (%s, %s, %s)",
                   (LOCAL_PROJECT_ID, DATASET, b"x\n1\n"))


def register_worker(build, age_seconds):
    worker_id = uuid4()
    with connect() as db:
        db.execute("INSERT INTO qbt_workers (id, build, last_seen) "
                   "VALUES (%s, %s, clock_timestamp() - %s * interval '1 second')",
                   (worker_id, build, age_seconds))
    return worker_id


def enqueue(build, state="queued", age_seconds=0, origin_kind=None, finished_age_seconds=None):
    run_id = uuid4()
    with connect() as db:
        db.execute("""
            INSERT INTO qbt_runs (id, project_id, dataset, build, options, created_at, state,
                                  origin_kind, finished_at)
            VALUES (%s, %s, %s, %s, %s, clock_timestamp() - %s * interval '1 second', %s, %s,
                    CASE WHEN %s::double precision IS NOT NULL
                        THEN clock_timestamp() - %s::double precision * interval '1 second' END)
        """, (run_id, LOCAL_PROJECT_ID, DATASET, build, Jsonb({}), age_seconds, state, origin_kind,
              finished_age_seconds, finished_age_seconds))
    return run_id


def assert_age(actual, expected):
    assert actual is not None
    assert abs(actual - expected) < TOLERANCE_SECONDS, (actual, expected)


def test_empty_capacity(monkeypatch):
    with scratch_database():
        with capacity_client(monkeypatch) as http:
            response = http.get("/capacity")
            assert response.status_code == 200
            assert response.headers["Cache-Control"] == "private, no-store"
            body = response.json()
            assert body["workers"] == {
                "compatible": 0, "newest_seen_seconds": None, "oldest_seen_seconds": None}
            assert body["queue"] == {"queued": 0, "running": 0, "oldest_queued_seconds": None}
            assert body["synthetic"] == {"last_completed_seconds": None}
            assert len(body["build"]) == 64
            assert "/capacity" not in http.get("/openapi.json").json()["paths"]


def test_workers_and_queue(monkeypatch):
    with scratch_database():
        initialize()
        seed_dataset()
        register_worker(api.BUILD, 5)
        register_worker(api.BUILD, 89)
        register_worker(api.BUILD, 400)
        register_worker("other-build", 1)
        enqueue(api.BUILD, "queued", 120)
        enqueue(api.BUILD, "queued", 30)
        enqueue(api.BUILD, "running", 60)
        with capacity_client(monkeypatch) as http:
            body = http.get("/capacity").json()
            # The 400-second-old heartbeat is past the 3 x 30s live grace: dead
            # workers do not count, and the oldest age is over live workers only.
            assert body["workers"]["compatible"] == 2
            assert_age(body["workers"]["newest_seen_seconds"], 5)
            assert_age(body["workers"]["oldest_seen_seconds"], 89)
            assert body["queue"]["queued"] == 2
            assert body["queue"]["running"] == 1
            assert_age(body["queue"]["oldest_queued_seconds"], 120)


def _create_account(owner=False):
    account_id = uuid4()
    token = secrets.token_urlsafe(32)
    assert len(token) == 43
    digest = hashlib.sha256(token.encode("ascii")).digest()
    with connect() as db:
        db.execute("INSERT INTO qbt_accounts (id, token_digest) VALUES (%s, %s)",
                   (account_id, digest))
        if owner:
            db.execute("UPDATE qbt_projects SET owner_id = %s WHERE id = %s",
                       (account_id, LOCAL_PROJECT_ID))
    return account_id, token


def test_capacity_requires_local_owner_in_shared_mode(monkeypatch):
    monkeypatch.setenv("QBT_SHARED_ACCESS", "1")
    with scratch_database():
        initialize()
        owner_id, token = _create_account(owner=True)
        other_id, other_token = _create_account()
        with capacity_client(monkeypatch) as http:
            assert http.get("/capacity").status_code == 401
            assert http.get("/capacity", auth=(str(other_id), other_token)).status_code == 403
            response = http.get("/capacity", auth=(str(owner_id), token))
            assert response.status_code == 200
            assert response.json()["workers"]["compatible"] == 0


def test_synthetic_completion_ignores_other_runs(monkeypatch):
    with scratch_database():
        initialize()
        seed_dataset()
        enqueue(api.BUILD, "succeeded", 120, origin_kind="synthetic", finished_age_seconds=90)
        enqueue(api.BUILD, "succeeded", 30, origin_kind=None, finished_age_seconds=10)
        enqueue(api.BUILD, "failed", 60, origin_kind="synthetic", finished_age_seconds=20)
        with capacity_client(monkeypatch) as http:
            body = http.get("/capacity").json()
            assert_age(body["synthetic"]["last_completed_seconds"], 90)


def test_submit_synthetic_run(monkeypatch):
    monkeypatch.setattr(api, "freeze_run", lambda dataset, options: Jsonb({"version": 1}))
    with scratch_database():
        initialize()
        seed_dataset()
        with capacity_client(monkeypatch) as http:
            response = http.post("/v1/runs", json={"dataset": DATASET, "synthetic": True},
                                 headers={"X-QBT-Request": "1"})
            assert response.status_code == 202, response.text
            run_id = response.json()["id"]
            with connect() as db:
                row = db.execute("SELECT origin_kind, state FROM qbt_runs WHERE id = %s",
                                 (run_id,)).fetchone()
            assert row["origin_kind"] == "synthetic"
            assert row["state"] == "queued"


def test_synthetic_copy_rejected(monkeypatch):
    with scratch_database():
        initialize()
        seed_dataset()
        with capacity_client(monkeypatch) as http:
            response = http.post("/v1/runs",
                                 json={"dataset": DATASET, "synthetic": True,
                                       "origin_run_id": str(uuid4())},
                                 headers={"X-QBT-Request": "1"})
            assert response.status_code == 422


def test_idempotency_key_distinguishes_synthetic(monkeypatch):
    monkeypatch.setattr(api, "freeze_run", lambda dataset, options: Jsonb({"version": 1}))
    key = uuid4().hex
    with scratch_database():
        initialize()
        seed_dataset()
        with capacity_client(monkeypatch) as http:
            headers = {"X-QBT-Request": "1", "Idempotency-Key": key}
            first = http.post("/v1/runs", json={"dataset": DATASET, "synthetic": True}, headers=headers)
            assert first.status_code == 202, first.text
            changed = http.post("/v1/runs", json={"dataset": DATASET}, headers=headers)
            assert changed.status_code == 409
            replay = http.post("/v1/runs", json={"dataset": DATASET, "synthetic": True}, headers=headers)
            assert replay.status_code == 202
            assert replay.json()["id"] == first.json()["id"]


def test_worker_claims_synthetic_run():
    with scratch_database():
        initialize()
        seed_dataset()
        run_id = enqueue(api.BUILD, "queued", 0, origin_kind="synthetic")
        claimed = claim(api.BUILD, 20)
        assert claimed is not None
        assert claimed["id"] == run_id
        with connect() as db:
            state = db.execute("SELECT state FROM qbt_runs WHERE id = %s", (run_id,)).fetchone()["state"]
        assert state == "running"


def test_migration_accepts_synthetic_origin():
    with scratch_database():
        initialize()
        with connect() as db:
            db.execute("INSERT INTO qbt_datasets (project_id, id, csv) VALUES (%s, %s, %s)",
                       (LOCAL_PROJECT_ID, DATASET, b"x\n1\n"))
            db.execute("""
                INSERT INTO qbt_runs (id, project_id, dataset, options, build, state, origin_kind)
                VALUES (gen_random_uuid(), %s, %s, '{}', 'test', 'queued', 'synthetic')
            """, (LOCAL_PROJECT_ID, DATASET))
            # The rejected insert must run in its own savepoint: a bare check
            # violation aborts the whole transaction, and the commit on leaving
            # the connection would then fail with InFailedSqlTransaction.
            try:
                with db.transaction():
                    db.execute("""
                        INSERT INTO qbt_runs (id, project_id, dataset, options, build, state, origin_kind)
                        VALUES (gen_random_uuid(), %s, %s, '{}', 'test', 'queued', 'bogus')
                    """, (LOCAL_PROJECT_ID, DATASET))
            except psycopg.errors.CheckViolation as exc:
                assert exc.diag.constraint_name == "qbt_runs_origin_kind_check"
            else:
                raise AssertionError("Unknown origin_kind accepted")
