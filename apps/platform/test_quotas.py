"""Per-project quota enforcement and idempotency checks on isolated PostgreSQL."""

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from threading import Barrier
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

from shared import connect, initialize, project_quotas

pytestmark = pytest.mark.db

PLATFORM = Path(__file__).resolve().parent
LOCAL_PROJECT_ID = "00000000-0000-0000-0000-000000000001"


@contextmanager
def isolated_database():
    dsn = os.environ["DATABASE_URL"]
    name = "qbt_quota_test_" + uuid4().hex
    with psycopg.connect(dsn, autocommit=True) as control:
        control.execute(sql.SQL("CREATE DATABASE {} TEMPLATE template0").format(sql.Identifier(name)))
        try:
            with patch.dict(os.environ, {"DATABASE_URL": make_conninfo(dsn, dbname=name)}):
                initialize()
                yield
        finally:
            control.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))


@contextmanager
def running_api(quotas):
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        port = server.getsockname()[1]
    base = f"http://127.0.0.1:{port}"
    env = {**os.environ, "QBT_SHARED_ACCESS": "0", **quotas}
    with tempfile.TemporaryFile() as logs:
        service = subprocess.Popen([
            sys.executable, "-m", "uvicorn", "api:app", "--app-dir", str(PLATFORM), "--port", str(port),
        ], env=env, stdout=logs, stderr=logs)
        try:
            deadline = time.monotonic() + 15
            while True:
                try:
                    with urlopen(base + "/healthz", timeout=1) as response:
                        assert response.status == 200
                    break
                except OSError:
                    if service.poll() is not None or time.monotonic() >= deadline:
                        logs.seek(0)
                        raise AssertionError(logs.read().decode(errors="replace")) from None
                    time.sleep(0.1)
            yield base
        finally:
            service.terminate()
            try:
                service.wait(10)
            except subprocess.TimeoutExpired:
                service.kill()
                service.wait()


def call(base, path, *, method="GET", status=200, raw=None, payload=None, headers=None):
    request_headers = {"X-QBT-Request": "1", **(headers or {})}
    data = raw
    if raw is not None:
        request_headers["Content-Type"] = "text/csv"
    if payload is not None:
        request_headers["Content-Type"] = "application/json"
        data = json.dumps(payload).encode()
    request = Request(base + path, method=method, data=data, headers=request_headers)
    try:
        response = urlopen(request, timeout=15)
    except HTTPError as error:
        response = error
    with response:
        body = response.read()
        assert response.code == status, (path, response.code, status, body[:1000])
        return json.loads(body) if response.headers.get_content_type() == "application/json" else body


def post_status(base, path, *, raw=None, payload=None):
    headers = {"X-QBT-Request": "1"}
    data = raw
    if raw is not None:
        headers["Content-Type"] = "text/csv"
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload).encode()
    request = Request(base + path, method="POST", data=data, headers=headers)
    try:
        response = urlopen(request, timeout=30)
    except HTTPError as error:
        response = error
    with response:
        response.read()
        return response.code


def table_counts():
    with connect() as db:
        datasets = db.execute("SELECT count(*) AS n FROM qbt_datasets WHERE project_id = %s",
                              (LOCAL_PROJECT_ID,)).fetchone()["n"]
        runs = db.execute("SELECT count(*) AS n FROM qbt_runs WHERE project_id = %s",
                          (LOCAL_PROJECT_ID,)).fetchone()["n"]
    return datasets, runs


def main():
    with patch.dict(os.environ, {}, clear=True):
        assert project_quotas(True) == {
            "datasets": 100,
            "dataset_bytes": 1024 * 1024 * 1024,
            "active_runs": 10,
        }
        assert project_quotas(False) == {"datasets": None, "dataset_bytes": None, "active_runs": None}
    with isolated_database():
        content = (PLATFORM / "fixtures" / "hourly.csv").read_bytes()
        different = content.replace(b",40,40,40,40,0", b",41,41,41,41,0")
        assert different != content
        with running_api({
            "QBT_MAX_DATASETS_PER_PROJECT": "10",
            "QBT_MAX_DATASET_BYTES_PER_PROJECT": str(len(content)),
            "QBT_MAX_ACTIVE_RUNS_PER_PROJECT": "1",
        }) as base:
            uploaded = call(base, "/v1/datasets", method="POST", status=201, raw=content)
            assert call(base, "/v1/datasets", method="POST", status=201, raw=content)["id"] == uploaded["id"]
            counts_before = table_counts()
            rejection = call(base, "/v1/datasets", method="POST", status=413, raw=different)
            assert "QBT_MAX_DATASET_BYTES_PER_PROJECT" in rejection["detail"]
            assert table_counts() == counts_before

        with running_api({
            "QBT_MAX_DATASETS_PER_PROJECT": "1",
            "QBT_MAX_DATASET_BYTES_PER_PROJECT": str(len(content) * 10),
            "QBT_MAX_ACTIVE_RUNS_PER_PROJECT": "1",
        }) as base:
            assert call(base, "/v1/datasets", method="POST", status=201, raw=content)["id"] == uploaded["id"]
            counts_before = table_counts()
            rejection = call(base, "/v1/datasets", method="POST", status=409, raw=different)
            assert "QBT_MAX_DATASETS_PER_PROJECT" in rejection["detail"]
            assert table_counts() == counts_before
            run_payload = {"dataset": uploaded["id"], "options": {"strategy": "DCA", "capital": 1000}}
            key = uuid4().hex
            first = call(base, "/v1/runs", method="POST", status=202, payload=run_payload,
                         headers={"Idempotency-Key": key})
            assert call(base, "/v1/runs", method="POST", status=202, payload=run_payload,
                        headers={"Idempotency-Key": key})["id"] == first["id"]
            counts_before = table_counts()
            rejection = call(base, "/v1/runs", method="POST", status=429, payload=run_payload)
            assert "QBT_MAX_ACTIVE_RUNS_PER_PROJECT" in rejection["detail"]
            assert table_counts() == counts_before
            rejection = call(base, f"/v1/runs/{first['id']}/repeat", method="POST", status=429)
            assert "QBT_MAX_ACTIVE_RUNS_PER_PROJECT" in rejection["detail"]
            assert table_counts() == counts_before

        with connect() as db:
            db.execute("UPDATE qbt_runs SET state = 'succeeded', finished_at = clock_timestamp() WHERE project_id = %s",
                       (LOCAL_PROJECT_ID,))
        first_extra = content.replace(b",50,55,50,55,1", b",51,55,50,55,1")
        second_extra = content.replace(b",50,55,50,55,1", b",52,55,50,55,1")
        assert first_extra != second_extra and first_extra != content and second_extra != content
        with running_api({
            "QBT_MAX_DATASETS_PER_PROJECT": "2",
            "QBT_MAX_DATASET_BYTES_PER_PROJECT": str(len(content) * 10),
            "QBT_MAX_ACTIVE_RUNS_PER_PROJECT": "1",
        }) as base:
            counts_before = table_counts()
            barrier = Barrier(2)

            def upload_concurrently(data):
                barrier.wait()
                return post_status(base, "/v1/datasets", raw=data)

            with ThreadPoolExecutor(max_workers=2) as workers:
                futures = [workers.submit(upload_concurrently, data) for data in (first_extra, second_extra)]
                upload_statuses = sorted(future.result() for future in futures)
            assert upload_statuses == [201, 409], upload_statuses
            counts_after_uploads = table_counts()
            assert counts_after_uploads == (counts_before[0] + 1, counts_before[1])

            payload = {"dataset": uploaded["id"], "options": {"strategy": "DCA", "capital": 1000}}

            submit_barrier = Barrier(2)

            def submit_concurrently(_):
                submit_barrier.wait()
                return post_status(base, "/v1/runs", payload=payload)

            with ThreadPoolExecutor(max_workers=2) as workers:
                futures = [workers.submit(submit_concurrently, index) for index in range(2)]
                submit_statuses = sorted(future.result() for future in futures)
            assert submit_statuses == [202, 429], submit_statuses
            counts_after_runs = table_counts()
            assert counts_after_runs == (counts_after_uploads[0], counts_after_uploads[1] + 1)
    print("Dataset count, dataset bytes, active runs, idempotency, and rejected-write checks passed")


def test_platform_quotas():
    main()


if __name__ == "__main__":
    main()
