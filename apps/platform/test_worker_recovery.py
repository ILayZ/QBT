"""Exercise worker leases against the same PostgreSQL schema as the API."""

import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Barrier, Event, Thread
from unittest.mock import patch
from uuid import uuid4

import pytest
from fastapi import HTTPException, Request
from psycopg import OperationalError
from psycopg.errors import IntegrityError, QueryCanceled
from psycopg.types.json import Jsonb

from shared import LOCAL_PROJECT_ID, connect, initialize
from shared import STANDARD_ARTIFACTS as ARTIFACTS
from worker import (
    DRAIN_EXPIRED_EXIT,
    MAX_ATTEMPTS,
    AttemptTimeout,
    Settings,
    claim,
    finish,
    process,
    read_progress,
    renew,
    run_once,
)
from worker import main as worker_main

LEASE = 2
HEARTBEAT = 0.1
FAKE_CLI = """#!/usr/bin/env python3
import os
import sys
import time
from pathlib import Path

binary = Path(__file__)
control = binary.parent.parent
mode = binary.parent.name
flags = ["--output", "--ledger", "--save-manifest", "--summary", "--equity"]
files = [Path(sys.argv[sys.argv.index(flag) + 1]) for flag in flags]
files[0].write_text("partial")
(control / f"{mode}.pid.tmp").write_text(str(os.getpid()))
(control / f"{mode}.pid.tmp").rename(control / f"{mode}.pid")
if mode == "held":
    progress = Path(os.environ["QBT_PROGRESS_FILE"])
    while not (control / "release").exists():
        if (control / "simulation").exists():
            (control / "simulation").replace(progress)
        time.sleep(0.02)
if mode != "partial":
    for file in files:
        file.write_text(f"{mode} {file.name}")
"""


@contextmanager
def stalled_object_server(method, body):
    """Send bytes inside each SDK inactivity limit, but exceed the attempt budget."""
    started, stop = Event(), Event()

    class Handler(BaseHTTPRequestHandler):
        def trickle(self, response):
            for byte in response:
                try:
                    self.wfile.write(bytes([byte]))
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    break
                started.set()
                if stop.wait(0.1):
                    break

        def do_GET(self):
            assert method == "GET"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.trickle(body)

        def do_PUT(self):
            assert method == "PUT"
            self.rfile.read(int(self.headers["Content-Length"]))
            # Trickling an unfinished response header keeps the SDK's inactivity
            # timer from racing the longer whole-attempt budget.
            self.trickle(b"HTTP/1.1 200 OK\r\nX-Test-Stall: " + b"x" * 256)

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", started
        finally:
            stop.set()
            server.shutdown()
            thread.join()


def wait_until(check, *, timeout=15):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = check()
        if result:
            return result
        time.sleep(0.02)
    raise AssertionError("Timed out waiting for the worker")


def process_status(pid):
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except (FileNotFoundError, ProcessLookupError):
        return None


def process_is_running(pid):
    # An orphan can remain a zombie until the host reaps it.
    return process_status(pid) not in (None, "Z")


def waiting_on_lock(application_name, count):
    with connect() as db:
        waiting = db.execute("""
            SELECT count(*) AS count FROM pg_stat_activity
            WHERE application_name = %s AND wait_event_type = 'Lock'
        """, (application_name,)).fetchone()["count"]
    return waiting == count


@pytest.mark.db
class WorkerRecoveryTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # api runs the CLI on import; deferring it keeps collection free of a built binary.
        from api import app

        initialize()
        app.state.shared_access = False

    def setUp(self):
        from api import app, cancel, status

        self.app, self.cancel, self.status = app, cancel, status
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        # Each worker gets its own mode via the executable path, not its child
        # environment. Identical bytes keep the build ID stable across workers.
        binary_content = (FAKE_CLI + f"# {uuid4()}\n").encode()
        for mode in ("held", "partial", "replacement"):
            mode_dir = self.work / mode
            mode_dir.mkdir()
            binary = mode_dir / "qbt"
            binary.write_bytes(binary_content)
            binary.chmod(0o755)
        self.build = sha256(binary_content).hexdigest()

        self.run_id = uuid4()
        content = (f"x\n{self.run_id.hex}\n").encode() * 2
        dataset = sha256(content).hexdigest()
        self.dataset, self.dataset_content = dataset, content
        with connect() as db:
            db.execute(
                "INSERT INTO qbt_datasets (project_id, id, csv) VALUES (%s, %s, %s)",
                (LOCAL_PROJECT_ID, dataset, content),
            )
            db.execute("INSERT INTO qbt_runs (id, project_id, dataset, build, options) VALUES (%s, %s, %s, %s, %s)",
                       (self.run_id, LOCAL_PROJECT_ID, dataset, self.build, Jsonb({})))
        self.addCleanup(self.remove_run, dataset)

    def remove_run(self, dataset):
        with connect() as db:
            db.execute("DELETE FROM qbt_artifacts WHERE run_id = %s", (self.run_id,))
            db.execute("DELETE FROM qbt_runs WHERE id = %s", (self.run_id,))
            db.execute("DELETE FROM qbt_datasets WHERE project_id = %s AND id = %s", (LOCAL_PROJECT_ID, dataset))

    def launch_worker(self, mode, timeout=20, **env):
        binary = self.work / mode / "qbt"
        worker = subprocess.Popen([sys.executable, str(Path(__file__).with_name("worker.py"))],
                                  env={**os.environ, "QBT_BINARY": str(binary), "TMPDIR": str(self.work),
                                       "QBT_WORKER_LEASE_SECONDS": str(LEASE),
                                       "QBT_WORKER_HEARTBEAT_SECONDS": str(HEARTBEAT),
                                       "QBT_WORKER_TIMEOUT_SECONDS": str(timeout), **env})
        self.addCleanup(self.stop_worker, worker)
        return worker

    def start_worker(self, mode, timeout=20):
        worker = self.launch_worker(mode, timeout)
        pidfile = self.work / f"{mode}.pid"
        wait_until(pidfile.exists)
        return worker, int(pidfile.read_text())

    @staticmethod
    def stop_worker(worker):
        if worker.poll() is None:
            worker.terminate()
        worker.wait(timeout=10)

    def run_status(self):
        request = Request({"type": "http", "app": self.app})
        return self.status(self.run_id, LOCAL_PROJECT_ID, request)

    def run_state(self):
        with connect() as db:
            return db.execute("""
                SELECT state, error, attempt, attempts, expires_at, clock_timestamp() AS observed_at
                FROM qbt_runs WHERE id = %s
            """, (self.run_id,)).fetchone()

    def artifacts(self):
        with connect() as db:
            return {row["name"]: row["content"] for row in db.execute(
                "SELECT name, content FROM qbt_artifacts WHERE run_id = %s", (self.run_id,))}

    def expire_lease(self):
        with connect() as db:
            self.expire_lease_in(db)

    def expire_lease_in(self, db):
        db.execute("UPDATE qbt_runs SET expires_at = clock_timestamp() WHERE id = %s", (self.run_id,))

    def lock_run(self, db):
        db.execute("SELECT id FROM qbt_runs WHERE id = %s FOR UPDATE", (self.run_id,))

    def write_artifacts(self, mode):
        for name in ARTIFACTS:
            (self.work / name).write_text(f"{mode} {name}")

    def assert_artifacts(self, mode):
        self.assertEqual(self.artifacts(), {name: f"{mode} {name}".encode() for name in ARTIFACTS})

    def test_active_worker_renews_past_original_expiry(self):
        _, pid = self.start_worker("held")
        original = self.run_state()
        wait_until(lambda: self.run_state()["observed_at"] > original["expires_at"])
        current = self.run_state()
        self.assertEqual(current["attempt"], original["attempt"])
        self.assertGreater(current["expires_at"], current["observed_at"])
        self.assertIsNone(claim(self.build, LEASE))
        self.assertTrue(process_is_running(pid))
        self.assertEqual(self.artifacts(), {})
        (self.work / "release").touch()
        wait_until(lambda: self.run_state()["state"] == "succeeded")
        self.assert_artifacts("held")

    def test_sigterm_keeps_real_lease_while_finishing_without_another_attempt(self):
        worker, pid = self.start_worker("held")
        original = self.run_state()
        worker.terminate()
        wait_until(lambda: self.run_state()["expires_at"] > original["expires_at"])
        self.assertIsNone(claim(self.build, LEASE))
        self.assertTrue(process_is_running(pid))
        (self.work / "release").touch()
        self.assertEqual(worker.wait(timeout=5), 0)
        final = self.run_state()
        self.assertEqual((final["state"], final["attempts"]), ("succeeded", 1))
        self.assert_artifacts("held")

    def test_sigterm_expiry_stops_child_then_allows_a_fenced_same_build_retry(self):
        worker = self.launch_worker("held", QBT_WORKER_DRAIN_SECONDS="0.5")
        pidfile = self.work / "held.pid"
        wait_until(pidfile.exists)
        pid = int(pidfile.read_text())
        worker.terminate()
        self.assertEqual(worker.wait(timeout=4), DRAIN_EXPIRED_EXIT)
        self.assertFalse(process_is_running(pid))
        self.assertEqual(self.run_state()["attempts"], 1)
        self.assertEqual(self.run_state()["state"], "running")
        self.assertEqual(self.artifacts(), {})
        self.assertIsNone(claim(self.build, LEASE))
        self.expire_lease()
        self.start_worker("replacement")
        wait_until(lambda: self.run_state()["state"] == "succeeded")
        self.assertEqual(self.run_state()["attempts"], 2)
        self.assert_artifacts("replacement")

    def test_progress_stages_without_worker_and_during_execution(self):
        queued = self.run_status()
        self.assertEqual(queued["attempt"], 0)
        self.assertEqual(queued["progress"], {"stage": "queued", "unit": None, "completed": None, "total": None})
        self.assertGreaterEqual(queued["queue_seconds"], 0)
        self.assertIsNone(queued["execution_seconds"])

        self.start_worker("held")
        loading = self.run_status()
        self.assertEqual(loading["progress"]["stage"], "loading")
        self.assertIsNone(loading["progress"]["total"])
        self.assertEqual(loading["attempt"], 1)

        update = self.work / "simulation.tmp"
        update.write_text('{"stage":"simulating","work":{"unit":"bars","completed":12,"total":30}}')
        update.rename(self.work / "simulation")
        wait_until(lambda: self.run_status()["progress"]["stage"] == "simulating")
        measured = self.run_status()
        self.assertEqual(measured["progress"], {"stage": "simulating", "unit": "bars", "completed": 12, "total": 30})
        self.assertEqual(measured["queue_seconds"], loading["queue_seconds"])
        self.assertGreater(measured["execution_seconds"], loading["execution_seconds"])
        self.assertEqual(measured["artifacts"], {})

        update.write_text('{"stage":"rendering","work":null}')
        update.rename(self.work / "simulation")
        wait_until(lambda: self.run_status()["progress"]["stage"] == "rendering")
        self.assertIsNone(self.run_status()["progress"]["total"])
        (self.work / "release").touch()
        wait_until(lambda: self.run_status()["state"] == "succeeded")
        published = self.run_status()
        self.assertEqual(published["progress"]["stage"], "published")
        self.assertEqual(set(published["artifacts"]), set(ARTIFACTS))
        self.assertEqual(published["execution_seconds"], self.run_status()["execution_seconds"])

    def test_malformed_and_complete_snapshots_are_ignored(self):
        path = self.work / "progress.json"
        self.assertIsNone(read_progress(path))
        for snapshot in ("[]", "[]garbage", '{"stage":"simulating","work":null}',
                         '{"stage":"simulating","work":{"unit":"bars","completed":true,"total":30}}',
                         '{"stage":"simulating","work":{"unit":"bars","completed":30,"total":30}}'):
            with self.subTest(snapshot=snapshot):
                path.write_text(snapshot)
                self.assertIsNone(read_progress(path))

    def test_worker_death_stops_cli_and_replacement_publishes(self):
        first, first_pid = self.start_worker("held")
        original = self.run_state()
        first.kill()
        first.wait(timeout=10)
        wait_until(lambda: not process_is_running(first_pid))
        self.assertEqual(self.artifacts(), {})
        self.assertEqual(self.run_state()["attempt"], original["attempt"])

        self.start_worker("replacement")
        wait_until(lambda: self.run_state()["state"] == "succeeded")
        self.assertEqual(self.run_state()["attempts"], 2)
        self.assert_artifacts("replacement")

    def test_replaced_worker_stops_its_cli_when_it_resumes(self):
        first, first_pid = self.start_worker("held")
        first.send_signal(signal.SIGSTOP)
        try:
            wait_until(lambda: process_status(first.pid) == "T")
            self.expire_lease()
            self.start_worker("replacement")
            wait_until(lambda: self.run_state()["state"] == "succeeded")
            self.assertTrue(process_is_running(first_pid))
        finally:
            first.send_signal(signal.SIGCONT)

        wait_until(lambda: not process_is_running(first_pid))
        self.assertEqual(self.run_state()["attempts"], 2)
        self.assert_artifacts("replacement")

    def test_expired_owner_cannot_renew_or_publish_around_takeover(self):
        first = claim(self.build, 20)
        report = {"stage": "simulating", "unit": "bars", "completed": 1, "total": 2}
        self.assertTrue(renew(first, 20, progress=report))
        self.assertEqual(self.run_status()["progress"], report)
        self.expire_lease()
        expired = self.run_status()
        self.assertEqual(expired["progress"]["stage"], "retrying")
        self.assertIsNone(expired["progress"]["total"])
        self.assertEqual(expired["error_class"], "lease_expired")
        self.assertFalse(renew(first, 20, progress=report))
        self.assertFalse(finish(first, self.work))
        self.assertEqual(self.artifacts(), {})

        barrier = Barrier(2, timeout=10)

        def competing_claim():
            barrier.wait()
            return claim(self.build, 20)

        with ThreadPoolExecutor(max_workers=2) as workers:
            futures = [workers.submit(competing_claim) for _ in range(2)]
            results = [future.result() for future in futures]
        claimed = [run for run in results if run is not None]
        self.assertEqual(len(claimed), 1)
        replacement = claimed[0]
        self.assertNotEqual(first["attempt"], replacement["attempt"])
        original_expiry = self.run_state()["expires_at"]

        self.write_artifacts("stale")
        self.assertFalse(renew(first, 20, progress=report))
        self.assertFalse(finish(first, self.work))
        self.assertFalse(finish(first, None, "Stale failure"))
        self.assertEqual(self.artifacts(), {})
        current = self.run_state()
        self.assertEqual(current["attempt"], replacement["attempt"])
        self.assertEqual(current["expires_at"], original_expiry)
        self.assertEqual(current["attempts"], 2)
        takeover = self.run_status()
        self.assertEqual(takeover["progress"]["stage"], "loading")
        self.assertIsNone(takeover["progress"]["total"])
        self.assertIsNone(takeover["error_class"])
        self.assertEqual(takeover["attempt"], 2)
        self.assertEqual(takeover["queue_seconds"], expired["queue_seconds"])

        self.write_artifacts("replacement")
        self.assertTrue(finish(replacement, self.work))
        self.assert_artifacts("replacement")

    def test_renew_and_finish_lose_if_lease_expires_while_waiting_for_lock(self):
        attempt = claim(self.build, 20)
        self.write_artifacts("stale")
        with patch.dict(os.environ, PGAPPNAME=self.run_id.hex), ThreadPoolExecutor(max_workers=2) as workers:
            with connect() as locker:
                self.lock_run(locker)
                heartbeat = workers.submit(renew, attempt, 20)
                publish = workers.submit(finish, attempt, self.work)
                wait_until(lambda: waiting_on_lock(self.run_id.hex, 2))
                self.expire_lease_in(locker)
            self.assertFalse(heartbeat.result())
            self.assertFalse(publish.result())
        self.assertEqual(self.run_state()["state"], "running")
        self.assertEqual(self.artifacts(), {})

    def test_cancel_and_finish_serialize_without_partial_artifacts(self):
        attempt = claim(self.build, 20)
        self.write_artifacts("finished")
        with patch.dict(os.environ, PGAPPNAME=self.run_id.hex), ThreadPoolExecutor(max_workers=2) as workers:
            with connect() as locker:
                self.lock_run(locker)
                cancel_run = workers.submit(self.cancel, self.run_id, LOCAL_PROJECT_ID)
                wait_until(lambda: waiting_on_lock(self.run_id.hex, 1))
                publish = workers.submit(finish, attempt, self.work)
                wait_until(lambda: waiting_on_lock(self.run_id.hex, 2))
            self.assertEqual(cancel_run.result()["state"], "cancelled")
            self.assertFalse(publish.result())
        self.assertFalse(renew(attempt, 20))
        self.assertEqual(self.run_state()["state"], "cancelled")
        self.assertEqual(self.run_status()["progress"]["stage"], "cancelled")
        self.assertEqual(self.artifacts(), {})

    def test_finish_before_cancel_retains_published_artifacts(self):
        attempt = claim(self.build, 20)
        self.write_artifacts("finished")
        with patch.dict(os.environ, PGAPPNAME=self.run_id.hex), ThreadPoolExecutor(max_workers=2) as workers:
            with connect() as locker:
                self.lock_run(locker)
                publish = workers.submit(finish, attempt, self.work)
                wait_until(lambda: waiting_on_lock(self.run_id.hex, 1))
                cancel_run = workers.submit(self.cancel, self.run_id, LOCAL_PROJECT_ID)
                wait_until(lambda: waiting_on_lock(self.run_id.hex, 2))
            self.assertTrue(publish.result())
            with self.assertRaises(HTTPException) as raised:
                cancel_run.result()
            self.assertEqual(raised.exception.status_code, 409)
        self.assertEqual(self.run_state()["state"], "succeeded")
        self.assert_artifacts("finished")

    def test_exhausted_crashes_fail_without_another_attempt(self):
        for _ in range(MAX_ATTEMPTS):
            self.assertIsNotNone(claim(self.build, 20))
            self.expire_lease()
        self.assertIsNone(claim(self.build, 20))
        failed = self.run_state()
        self.assertEqual(failed["state"], "failed")
        self.assertEqual(failed["error"], "Worker retry limit reached")
        self.assertEqual(failed["attempts"], MAX_ATTEMPTS)
        self.assertEqual(self.run_status()["error_class"], "retry_limit")
        self.assertIsNone(failed["attempt"])
        self.assertIsNone(failed["expires_at"])
        self.assertEqual(self.artifacts(), {})

    def test_incomplete_success_rolls_back_the_partial_artifact(self):
        worker, pid = self.start_worker("partial")
        wait_until(lambda: self.run_state()["state"] == "failed")
        self.assertIn("orders.csv", self.run_state()["error"])
        self.assertEqual(self.run_status()["error_class"], "publication")
        self.assertEqual(self.artifacts(), {})
        self.assertFalse(process_is_running(pid))
        self.assertIsNone(worker.poll())

    def test_blocked_heartbeat_stops_cli_and_leaves_an_attempt_to_recover(self):
        first, pid = self.start_worker("held")
        with connect() as locker:
            self.lock_run(locker)
            wait_until(lambda: not process_is_running(pid))
            self.assertIsNone(first.poll())
            self.assertEqual(self.artifacts(), {})
            self.stop_worker(first)
            self.expire_lease_in(locker)
        self.start_worker("replacement")
        wait_until(lambda: self.run_state()["state"] == "succeeded")
        self.assertEqual(self.run_state()["attempts"], 2)
        self.assert_artifacts("replacement")

    def test_timeout_kills_cli_and_records_failure(self):
        worker, pid = self.start_worker("held", timeout=1)
        wait_until(lambda: self.run_state()["state"] == "failed")
        self.assertIn("timed out", self.run_state()["error"])
        self.assertEqual(self.run_status()["error_class"], "execution_timeout")
        self.assertEqual(self.artifacts(), {})
        self.assertFalse(process_is_running(pid))
        self.assertIsNone(worker.poll())

    @unittest.skipUnless(sys.platform == "linux", "hard synchronous I/O deadline requires Linux service")
    def test_attempt_deadline_includes_streamed_dataset_read(self):
        with connect() as db:
            db.execute("""
                UPDATE qbt_datasets SET csv = NULL, object_key = %s, object_sha256 = id, object_size = %s
                WHERE project_id = %s AND id = %s
            """, (f"test/{self.dataset}", len(self.dataset_content), LOCAL_PROJECT_ID, self.dataset))
        self.assert_object_timeout("GET", "loading")
        self.assertFalse((self.work / "replacement.pid").exists())

    @unittest.skipUnless(sys.platform == "linux", "hard synchronous I/O deadline requires Linux service")
    def test_attempt_deadline_includes_artifact_upload(self):
        self.assert_object_timeout("PUT", "publishing", timeout=8)
        self.assertTrue((self.work / "replacement.pid").exists())

    def assert_object_timeout(self, method, stage, *, timeout=3):
        with stalled_object_server(method, self.dataset_content) as (endpoint, started):
            worker = self.launch_worker(
                "replacement", timeout=timeout, QBT_OBJECT_ENDPOINT=endpoint, QBT_OBJECT_BUCKET="isolated",
                AWS_ACCESS_KEY_ID="test", AWS_SECRET_ACCESS_KEY="test",
                AWS_DEFAULT_REGION="us-east-1", AWS_EC2_METADATA_DISABLED="true",
                QBT_WORKER_LEASE_SECONDS="20", NO_PROXY="127.0.0.1",
            )
            self.assertTrue(started.wait(timeout + 5), f"Worker never reached {stage}")
            # Worker startup/CLI scheduling is not part of this assertion. The
            # blocked response must end within the attempt budget plus cleanup.
            wait_until(lambda: self.run_state()["state"] == "failed", timeout=timeout + 2.5)
            self.assertEqual(self.run_status()["error_class"], "execution_timeout")
            self.assertEqual(self.artifacts(), {})
            self.assertIsNone(worker.poll())

    def test_failure_write_unavailable_leaves_attempt_to_expire(self):
        run = claim(self.build, 30)
        self.assertIsNotNone(run)
        original = self.run_state()
        for error in (AttemptTimeout, OperationalError, QueryCanceled):
            with self.subTest(error=error.__name__):
                with patch("worker.simulate", side_effect=AttemptTimeout("Worker attempt timed out")), \
                        patch("worker.finish", side_effect=error) as failure_write, \
                        self.assertLogs("qbt.worker", level="WARNING") as logs:
                    process(run, Settings())
                failure_write.assert_called_once()
                self.assertEqual(failure_write.call_args.kwargs["error_class"], "execution_timeout")
                [record] = logs.records
                self.assertEqual(record.getMessage(), "failure_write_unavailable")
                self.assertEqual(record.error_class, "execution_timeout")
                state = self.run_state()
                for key in ("state", "attempt", "attempts", "expires_at", "error"):
                    self.assertEqual(state[key], original[key])
                self.assertEqual(self.artifacts(), {})

    def test_unexpected_iteration_error_is_logged_and_loop_continues(self):
        settings = Settings(lease=20, heartbeat=HEARTBEAT, timeout=20)
        with patch("worker.claim", side_effect=[IntegrityError("duplicate key"), None]), \
                self.assertLogs("qbt.worker", level="ERROR") as logs:
            self.assertFalse(run_once(self.build, settings))
            self.assertFalse(run_once(self.build, settings))
        self.assertIn("Worker iteration failed", logs.output[0])

    def test_lost_lease_is_logged(self):
        settings = Settings(lease=20, heartbeat=HEARTBEAT, timeout=20)
        run = claim(self.build, 20)
        self.assertIsNotNone(run)
        self.cancel(self.run_id, LOCAL_PROJECT_ID)
        with self.assertLogs("qbt.worker", level="WARNING") as logs:
            process(run, settings)
        self.assertEqual(logs.records[0].getMessage(), "lost_lease")
        self.assertEqual(logs.records[0].run_id, str(self.run_id))
        self.assertEqual(logs.records[0].project_id, str(LOCAL_PROJECT_ID))
        self.assertEqual(self.run_state()["state"], "cancelled")


class WorkerShutdownTest(unittest.TestCase):
    @unittest.skipUnless(os.name == "posix", "SIGTERM handler requires POSIX")
    def test_idle_shutdown_records_stop_without_interrupting_work(self):
        self.addCleanup(signal.signal, signal.SIGTERM, signal.getsignal(signal.SIGTERM))

        def interrupt_iteration(*_):
            signal.raise_signal(signal.SIGTERM)
            return False

        with patch("worker.database_pool"), patch("worker.initialize_runtime"), patch("worker.build_id"), \
                patch("worker.run_once", side_effect=interrupt_iteration) as iteration, \
                patch("worker.Poller.wait", side_effect=AssertionError("Worker ignored SIGTERM")):
            worker_main()
        iteration.assert_called_once()


if __name__ == "__main__":
    unittest.main()
