"""Hit the same pool boundary used by the HTTP service and worker."""

import os
import time
from unittest.mock import Mock

import psycopg
import pytest
from fastapi.testclient import TestClient

import shared
import worker

pytestmark = pytest.mark.db


@pytest.fixture
def database(monkeypatch):
    dsn = os.environ.get("DATABASE_URL")
    if not dsn:
        pytest.skip("Set DATABASE_URL to a disposable PostgreSQL database")
    monkeypatch.setenv("QBT_DB_POOL_MIN", "1")
    monkeypatch.setenv("QBT_DB_POOL_MAX", "1")
    monkeypatch.setenv("QBT_DB_POOL_WAIT_SECONDS", "0.25")
    return dsn


@pytest.mark.parametrize(("options", "expected"), [
    ({}, {}),
    ({"timeout": 0.25}, {"connect_timeout": 2}),
    ({"timeout": 2.25}, {"connect_timeout": 3}),
    ({"timeout": 2.25, "connect_timeout": 5}, {"connect_timeout": 5}),
    ({"connect_timeout": 4, "autocommit": True}, {"connect_timeout": 4, "autocommit": True}),
])
def test_direct_connection_timeout_uses_libpq_options(monkeypatch, options, expected):
    dsn = "postgresql:///standalone"
    monkeypatch.setenv("DATABASE_URL", dsn)
    driver = Mock()
    monkeypatch.setattr(shared.psycopg, "connect", driver)

    assert shared.connect(**options) is driver.return_value
    driver.assert_called_once_with(dsn, row_factory=shared.dict_row, **expected)


def test_regular_api_route_returns_503_when_pool_is_exhausted(database, monkeypatch):
    import api

    monkeypatch.setenv("QBT_ALLOWED_HOSTS", "testserver")
    monkeypatch.setenv("QBT_SHARED_ACCESS", "0")
    with TestClient(api.app) as client:
        with shared.connect():
            start = time.monotonic()
            response = client.get("/v1/datasets")
            elapsed = time.monotonic() - start
        assert response.status_code == 503
        assert response.json() == {"detail": "Database unavailable"}
        assert response.headers["Cache-Control"] == "private, no-store"
        assert elapsed < 2
        assert client.get("/v1/datasets").status_code == 200
    assert shared._pool is None


def test_reused_transaction_releases_lock_and_local_setting(database):
    with shared.database_pool(default_max=1, connect_timeout=3):
        with pytest.raises(RuntimeError, match="abort transaction"), shared.connect() as db:
            backend_pid = db.info.backend_pid
            db.execute("SELECT pg_advisory_xact_lock(735602141)")
            db.execute("SET LOCAL statement_timeout = '48ms'")
            raise RuntimeError("abort transaction")

        with shared.connect() as db:
            assert db.info.backend_pid == backend_pid
            assert db.execute("SHOW statement_timeout").fetchone()["statement_timeout"] != "48ms"
            assert db.execute("""
                SELECT count(*) AS locks FROM pg_locks WHERE locktype = 'advisory' AND pid = pg_backend_pid()
            """).fetchone()["locks"] == 0


def test_idle_worker_reuses_connection_for_ten_seconds(database, monkeypatch):
    monkeypatch.setenv("QBT_DB_POOL_MAX", "2")
    settings = worker.Settings()
    poller = worker.Poller(settings)
    # This build ID cannot match a legitimate CLI SHA; isolated from normal queue work.
    build = "qbt-test-db-pool-idle"
    with shared.database_pool(default_max=2, connect_timeout=5, required_capacity=2) as pool:
        shared.initialize()
        assert not worker.run_once(build, settings, poller.should_reconcile())
        before = pool.get_stats().get("connections_num", 0)
        polls = 0
        start = time.monotonic()
        while time.monotonic() - start < 10:
            assert not worker.run_once(build, settings, poller.should_reconcile())
            polls += 1
            poller.wait(False)

        assert before == 1
        assert pool.get_stats().get("connections_num", 0) == before
        assert polls >= 5


def test_worker_recovers_after_server_drops_a_pooled_session(database, monkeypatch):
    monkeypatch.setenv("QBT_DB_POOL_MAX", "2")
    settings = worker.Settings()
    build = "qbt-test-db-pool-recovery"
    with shared.database_pool(default_max=2, connect_timeout=5, required_capacity=2):
        shared.initialize()
        with shared.connect() as db:
            backend_pid = db.info.backend_pid
        with psycopg.connect(database, autocommit=True) as control:
            # Positive confirmation that PostgreSQL terminated, not just signaled, the pooled backend.
            assert control.execute("SELECT pg_terminate_backend(%s, 5000)", (backend_pid,)).fetchone()[0]

        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            # Pool timeouts may interrupt a tick after a dead connection, but cannot end the worker.
            assert not worker.run_once(build, settings)
            with psycopg.connect(database) as control:
                row = control.execute("SELECT build FROM qbt_workers WHERE id = %s", (worker.WORKER_ID,)).fetchone()
            if row == (build,):
                break
            time.sleep(0.05)
        else:
            pytest.fail("worker did not renew its reconciler heartbeat after the pooled session dropped")

        with shared.connect() as db:
            assert db.info.backend_pid != backend_pid
