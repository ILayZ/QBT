"""Exercise finished-run retention and stale worker cleanup against PostgreSQL."""

import unittest
from uuid import uuid4

import pytest
from psycopg.types.json import Jsonb

from manage_retention import retain
from shared import connect, initialize
from worker import WORKER_ID, reconcile

pytestmark = pytest.mark.db

OLDER_THAN_DAYS = 30


class RetentionTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        initialize()

    def setUp(self):
        self.account_id = uuid4()
        self.project_id = uuid4()
        self.dataset_id = uuid4().hex
        self.run_ids = []
        self.worker_ids = []
        with connect() as db:
            db.execute("INSERT INTO qbt_accounts (id, token_digest) VALUES (%s, %s)", (self.account_id, b"x" * 32))
            db.execute("INSERT INTO qbt_projects (id, name, owner_id) VALUES (%s, %s, %s)",
                       (self.project_id, "Retention test", self.account_id))
            db.execute("INSERT INTO qbt_datasets (project_id, id, csv) VALUES (%s, %s, %s)",
                       (self.project_id, self.dataset_id, b"x\n1\n"))
        self.addCleanup(self.remove_rows)

    def remove_rows(self):
        with connect() as db:
            db.execute("UPDATE qbt_runs SET origin_run_id = NULL WHERE id = ANY(%s)", (self.run_ids,))
            db.execute("DELETE FROM qbt_artifacts WHERE run_id = ANY(%s)", (self.run_ids,))
            db.execute("DELETE FROM qbt_runs WHERE id = ANY(%s)", (self.run_ids,))
            db.execute("DELETE FROM qbt_workers WHERE id = ANY(%s)", (self.worker_ids + [WORKER_ID],))
            db.execute("DELETE FROM qbt_datasets WHERE project_id = %s AND id = %s",
                       (self.project_id, self.dataset_id))
            db.execute("DELETE FROM qbt_projects WHERE id = %s", (self.project_id,))
            db.execute("DELETE FROM qbt_accounts WHERE id = %s", (self.account_id,))

    def add_run(self, state, age_days=None, origin_run_id=None):
        run_id = uuid4()
        self.run_ids.append(run_id)
        with connect() as db:
            db.execute("""
                INSERT INTO qbt_runs (id, project_id, dataset, build, options, state, finished_at, origin_run_id)
                VALUES (%s, %s, %s, 'retention-test', %s, %s,
                    CASE WHEN %s::integer IS NULL THEN NULL
                         ELSE clock_timestamp() - %s * interval '1 day' END, %s)
            """, (run_id, self.project_id, self.dataset_id, Jsonb({}), state,
                  age_days, age_days, origin_run_id))
        return run_id

    def run_exists(self, run_id):
        with connect() as db:
            return db.execute("SELECT 1 FROM qbt_runs WHERE id = %s", (run_id,)).fetchone() is not None

    def test_deletes_old_runs_and_artifacts_but_keeps_recent_queued_and_referenced_runs(self):
        deletable = self.add_run("succeeded", 60)
        protected_old = self.add_run("succeeded", 60)
        recent = self.add_run("succeeded", 1)
        queued = self.add_run("queued")
        kept_repeat = self.add_run("queued", origin_run_id=protected_old)
        with connect() as db:
            db.cursor().executemany("INSERT INTO qbt_artifacts (run_id, name, content) VALUES (%s, %s, %s)", [
                (deletable, "report.html", b"deletable report"),
                (protected_old, "report.html", b"protected report"),
            ])

        preview = retain(OLDER_THAN_DAYS, self.project_id, dry_run=True)
        self.assertEqual(preview, {self.project_id: 1})
        self.assertTrue(all(self.run_exists(run_id) for run_id in
                            (deletable, protected_old, recent, queued, kept_repeat)))
        with connect() as db:
            self.assertEqual(db.execute("SELECT count(*) AS count FROM qbt_artifacts WHERE run_id = %s",
                                        (deletable,)).fetchone()["count"], 1)

        deleted = retain(OLDER_THAN_DAYS, self.project_id)
        self.assertEqual(deleted, {self.project_id: 1})
        self.assertFalse(self.run_exists(deletable))
        self.assertTrue(all(self.run_exists(run_id) for run_id in
                            (protected_old, recent, queued, kept_repeat)))
        with connect() as db:
            self.assertEqual(db.execute("SELECT count(*) AS count FROM qbt_artifacts WHERE run_id = %s",
                                        (deletable,)).fetchone()["count"], 0)

    def test_reconcile_removes_old_worker_rows_and_keeps_fresh_rows(self):
        stale, fresh = uuid4(), uuid4()
        self.worker_ids.extend((stale, fresh))
        with connect() as db:
            db.cursor().executemany("""
                INSERT INTO qbt_workers (id, build, last_seen)
                VALUES (%s, 'retention-test', clock_timestamp() - %s * interval '1 day')
            """, [(stale, 2), (fresh, 0)])

        reconcile("retention-test", 30)
        with connect() as db:
            present = {row["id"] for row in db.execute(
                "SELECT id FROM qbt_workers WHERE id = ANY(%s)", ([stale, fresh],))}
        self.assertNotIn(stale, present)
        self.assertIn(fresh, present)


if __name__ == "__main__":
    unittest.main()
