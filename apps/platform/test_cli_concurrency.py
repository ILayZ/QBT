"""Verify that API CLI calls wait for a bounded slot and return 503 when none frees up."""

import os
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.conninfo import make_conninfo

from shared import connect, initialize

pytestmark = pytest.mark.db

FIXTURE = Path(__file__).with_name("fixtures") / "hourly.csv"
WRITE_HEADERS = {"X-QBT-Request": "1"}


class CliConcurrencyTest(unittest.TestCase):
    def setUp(self):
        # api runs the CLI on import; deferring it keeps collection free of a built binary.
        import api

        self.api = api
        dsn = os.environ["DATABASE_URL"]
        schema = "test_cli_" + uuid4().hex
        with connect(autocommit=True) as db:
            db.execute(f"CREATE SCHEMA {schema}")

        def drop_schema():
            with psycopg.connect(dsn, autocommit=True) as db:
                db.execute(f"DROP SCHEMA {schema} CASCADE")

        self.addCleanup(drop_schema)
        env = {"DATABASE_URL": make_conninfo(dsn, options=f"-c search_path={schema}"), "QBT_SHARED_ACCESS": "0",
               "QBT_ALLOWED_HOSTS": "testserver"}
        self.enterContext(patch.dict(os.environ, env))
        initialize()

    def test_free_slot_is_acquired_and_released(self):
        slots = threading.BoundedSemaphore(1)
        with patch.object(self.api, "CLI_SLOTS", slots):
            with self.api.cli_slot():
                self.assertFalse(slots.acquire(blocking=False))
            self.assertTrue(slots.acquire(blocking=False))
            slots.release()

    def test_busy_slot_returns_503_with_retry_after(self):
        slots = threading.BoundedSemaphore(1)
        self.enterContext(patch.object(self.api, "CLI_SLOTS", slots))
        self.enterContext(patch.object(self.api, "CLI_SLOT_TIMEOUT_SECONDS", 0.1))
        with TestClient(self.api.app) as client:
            upload = client.post("/v1/datasets", content=FIXTURE.read_bytes(),
                                 headers={"Content-Type": "text/csv", **WRITE_HEADERS})
            self.assertEqual(upload.status_code, 201, upload.text)
            body = {"dataset": upload.json()["id"]}

            slots.acquire()
            try:
                busy = client.post("/v1/runs/validate", json=body, headers=WRITE_HEADERS)
                upload_busy = client.post("/v1/datasets", content=FIXTURE.read_bytes() + b"\n",
                                          headers={"Content-Type": "text/csv", **WRITE_HEADERS})
            finally:
                slots.release()
            self.assertEqual(busy.status_code, 503, busy.text)
            self.assertEqual(busy.headers["Retry-After"], "5")
            self.assertEqual(upload_busy.status_code, 503, upload_busy.text)
            self.assertEqual(upload_busy.headers["Retry-After"], "5")

            free = client.post("/v1/runs/validate", json=body, headers=WRITE_HEADERS)
            self.assertEqual(free.status_code, 200, free.text)


if __name__ == "__main__":
    unittest.main()
