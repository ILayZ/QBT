"""Runs pinned to a build that no live worker serves fail; other runs are untouched."""

import unittest
from uuid import uuid4

import pytest
from psycopg.types.json import Jsonb

from shared import LOCAL_PROJECT_ID, connect, initialize
from worker import WORKER_ID, reconcile

pytestmark = pytest.mark.db

LEASE = 20
OLD = 3 * LEASE + 60


class StaleBuildTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        initialize()

    def setUp(self):
        self.live = uuid4().hex
        self.dead = uuid4().hex
        self.dataset = uuid4().hex
        self.run_ids = []
        self.worker_ids = []
        with connect() as db:
            db.execute("INSERT INTO qbt_datasets (project_id, id, csv) VALUES (%s, %s, %s)",
                       (LOCAL_PROJECT_ID, self.dataset, b"x\n1\n"))
        self.addCleanup(self.remove_rows)

    def remove_rows(self):
        with connect() as db:
            db.execute("DELETE FROM qbt_runs WHERE id = ANY(%s)", (self.run_ids,))
            db.execute("DELETE FROM qbt_workers WHERE id = ANY(%s)", (self.worker_ids + [WORKER_ID],))
            db.execute("DELETE FROM qbt_datasets WHERE project_id = %s AND id = %s", (LOCAL_PROJECT_ID, self.dataset))

    def enqueue(self, build, age, state="queued", attempts=0, lease_age=-3600):
        run_id = uuid4()
        self.run_ids.append(run_id)
        with connect() as db:
            db.execute("""
                INSERT INTO qbt_runs (id, project_id, dataset, build, options, created_at, state, attempts, expires_at)
                VALUES (%s, %s, %s, %s, %s, clock_timestamp() - %s * interval '1 second', %s,
                    %s, CASE WHEN %s = 'running' THEN clock_timestamp() - %s * interval '1 second' END)
            """, (run_id, LOCAL_PROJECT_ID, self.dataset, build, Jsonb({}), age, state, attempts, state, lease_age))
        return run_id

    def register(self, build, age):
        worker_id = uuid4()
        self.worker_ids.append(worker_id)
        with connect() as db:
            db.execute(
                "INSERT INTO qbt_workers (id, build, last_seen) "
                "VALUES (%s, %s, clock_timestamp() - %s * interval '1 second')",
                (worker_id, build, age),
            )

    def state(self, run_id):
        with connect() as db:
            return db.execute(
                "SELECT state, error, error_class, finished_at, attempt, expires_at, run_progress "
                "FROM qbt_runs WHERE id = %s", (run_id,),
            ).fetchone()

    def test_old_run_for_undeployed_build_fails(self):
        self.register(self.dead, OLD)
        run_id = self.enqueue(self.dead, OLD)
        reconcile(self.live, LEASE)
        row = self.state(run_id)
        self.assertEqual(row["state"], "failed")
        self.assertEqual(row["error_class"], "build_unavailable")
        self.assertEqual(row["error"], f"QBT build {self.dead[:12]} is no longer deployed")
        self.assertIsNotNone(row["finished_at"])

    def test_run_for_live_build_is_untouched(self):
        self.register(self.live, 0)
        run_id = self.enqueue(self.live, OLD)
        reconcile(self.live, LEASE)
        self.assertEqual(self.state(run_id)["state"], "queued")

    def test_run_for_build_served_by_another_live_worker_is_untouched(self):
        self.register(self.dead, 0)
        run_id = self.enqueue(self.dead, OLD)
        reconcile(self.live, LEASE)
        self.assertEqual(self.state(run_id)["state"], "queued")

    def test_fresh_run_within_grace_is_untouched(self):
        run_id = self.enqueue(self.dead, 0)
        reconcile(self.live, LEASE)
        self.assertEqual(self.state(run_id)["state"], "queued")

    def test_leased_run_is_untouched(self):
        run_id = self.enqueue(self.dead, OLD, state="running")
        reconcile(self.live, LEASE)
        self.assertEqual(self.state(run_id)["state"], "running")

    def test_expired_run_for_undeployed_build_fails(self):
        run_id = self.enqueue(self.dead, OLD, state="running", attempts=1, lease_age=OLD)
        before = self.state(run_id)
        reconcile(self.live, LEASE)
        row = self.state(run_id)
        self.assertEqual(row["state"], "failed")
        self.assertEqual(row["error_class"], "build_unavailable")
        self.assertEqual(row["error"], f"QBT build {self.dead[:12]} is no longer deployed")
        self.assertIsNone(row["attempt"])
        self.assertIsNone(row["expires_at"])
        self.assertIsNone(row["run_progress"])
        self.assertEqual(row["finished_at"], before["expires_at"])

    def test_expired_run_for_live_build_is_untouched(self):
        self.register(self.dead, 0)
        run_id = self.enqueue(self.dead, OLD, state="running", attempts=1, lease_age=OLD)
        before = self.state(run_id)
        reconcile(self.live, LEASE)
        row = self.state(run_id)
        self.assertEqual(row["state"], "running")
        self.assertEqual(row["attempt"], before["attempt"])
        self.assertEqual(row["expires_at"], before["expires_at"])


if __name__ == "__main__":
    unittest.main()
