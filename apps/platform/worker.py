import json
import logging
import math
import os
import signal
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from threading import Timer, current_thread, main_thread
from uuid import uuid4

from psycopg import OperationalError
from psycopg.errors import QueryCanceled
from psycopg.types.json import Jsonb

import object_storage as storage
from cli_environment import cli_environment
from shared import (
    ARTIFACTS,
    BINARY,
    STANDARD_ARTIFACTS,
    build_id,
    configure_logging,
    connect,
    database_pool,
    initialize_runtime,
    option_flags,
)

MAX_ATTEMPTS = 3
IDLE_SECONDS = 0.5
IDLE_STOP_CHECK_SECONDS = 0.1
WORKER_ID = uuid4()
RENEW_TIMEOUT_SECONDS = 5
FAILURE_WRITE_TIMEOUT_SECONDS = 2
DRAIN_EXPIRED_EXIT = 75
LOGGER = logging.getLogger("qbt.worker")


@dataclass(frozen=True)
class Settings:
    lease: float = 30
    heartbeat: float = 1
    timeout: float = 300
    idle_max: float = 2
    drain: float = 20

    @classmethod
    def from_environment(cls):
        values = {}
        for field, key, default in (
            ("lease", "QBT_WORKER_LEASE_SECONDS", cls.lease),
            ("heartbeat", "QBT_WORKER_HEARTBEAT_SECONDS", cls.heartbeat),
            ("timeout", "QBT_WORKER_TIMEOUT_SECONDS", cls.timeout),
            ("idle_max", "QBT_WORKER_IDLE_MAX_SECONDS", cls.idle_max),
            ("drain", "QBT_WORKER_DRAIN_SECONDS", cls.drain),
        ):
            try:
                value = float(os.environ.get(key, default))
                if not math.isfinite(value) or value <= 0:
                    raise ValueError()
            except ValueError:
                raise ValueError(f"{key} must be a finite positive number") from None
            values[field] = value
        if values["heartbeat"] >= values["lease"]:
            raise ValueError("QBT_WORKER_HEARTBEAT_SECONDS must be shorter than QBT_WORKER_LEASE_SECONDS")
        if values["idle_max"] < IDLE_SECONDS:
            raise ValueError(f"QBT_WORKER_IDLE_MAX_SECONDS must be at least {IDLE_SECONDS}")
        if values["drain"] > 20:
            raise ValueError("QBT_WORKER_DRAIN_SECONDS must not exceed 20 seconds")
        return cls(**values)


class Poller:
    def __init__(self, settings, *, clock=time.monotonic, sleep=time.sleep, stop_requested=None):
        self.settings = settings
        self.clock = clock
        self.sleep = sleep
        self.stop_requested = stop_requested
        self.idle = IDLE_SECONDS
        self.last_reconcile = None

    def should_reconcile(self):
        now = self.clock()
        if self.last_reconcile is not None and now - self.last_reconcile < self.settings.lease:
            return False
        self.last_reconcile = now
        return True

    def wait(self, claimed):
        if claimed:
            self.idle = IDLE_SECONDS
            return
        if self.stop_requested is None:
            self.sleep(self.idle)
        else:
            # SIGTERM's non-raising handler lets Python restart sleep. Keep the
            # database backoff intact but observe stop requests between slices,
            # without acquiring a lock from inside the signal handler.
            until = self.clock() + self.idle
            while not self.stop_requested():
                remaining = until - self.clock()
                if remaining <= 0:
                    break
                self.sleep(min(remaining, IDLE_STOP_CHECK_SECONDS))
        self.idle = min(self.idle * 2, self.settings.idle_max)


def log_run(level, event, run, error_class=None, **details):
    fields = {"run_id": str(run["id"]), "project_id": str(run["project_id"]), **details}
    if error_class is not None:
        fields["error_class"] = error_class
    LOGGER.log(level, event, extra=fields)


def claim(build, lease):
    with connect() as db:
        failed = db.execute("""
            WITH exhausted AS (
                SELECT id FROM qbt_runs
                WHERE state = 'running' AND expires_at <= clock_timestamp() AND attempts >= %s
                FOR UPDATE SKIP LOCKED
            )
            UPDATE qbt_runs r SET state = 'failed', error = 'Worker retry limit reached',
                error_class = 'retry_limit', finished_at = r.expires_at,
                attempt = NULL, expires_at = NULL, run_progress = NULL
            FROM exhausted WHERE r.id = exhausted.id RETURNING r.id, r.project_id
        """, (MAX_ATTEMPTS,)).fetchall()
        run = db.execute("""
            WITH candidate AS (
                SELECT id FROM qbt_runs
                WHERE build = %s AND attempts < %s
                    AND (state = 'queued' OR (state = 'running' AND expires_at <= clock_timestamp()))
                ORDER BY created_at, id LIMIT 1 FOR UPDATE SKIP LOCKED
            )
            UPDATE qbt_runs r SET state = 'running', attempts = attempts + 1, attempt = %s,
                expires_at = clock_timestamp() + %s * interval '1 second',
                first_started_at = COALESCE(first_started_at, CASE WHEN attempts = 0 THEN clock_timestamp() END),
                attempt_started_at = clock_timestamp(), run_progress = '{"stage":"loading"}'::jsonb
            FROM candidate WHERE r.id = candidate.id
            RETURNING r.id, r.project_id, r.dataset, r.options, r.attempt, r.resolved_spec
        """, (build, MAX_ATTEMPTS, uuid4(), lease)).fetchone()
    for row in failed:
        log_run(logging.WARNING, "failed", row, "retry_limit")
    if run is not None:
        log_run(logging.INFO, "claimed", run)
    return run


def reconcile(build, lease):
    # Queued runs for a build that no live worker serves would otherwise wait forever.
    grace = 3 * lease
    with connect() as db:
        db.execute("""
            INSERT INTO qbt_workers (id, build, last_seen) VALUES (%s, %s, clock_timestamp())
            ON CONFLICT (id) DO UPDATE SET build = EXCLUDED.build, last_seen = EXCLUDED.last_seen
        """, (WORKER_ID, build))
        db.execute("DELETE FROM qbt_workers WHERE last_seen < clock_timestamp() - interval '1 day'")
        failed = db.execute("""
            WITH stranded AS (
                SELECT r.id, r.build, r.state, r.expires_at FROM qbt_runs r
                WHERE (r.state = 'queued' AND r.created_at <= clock_timestamp() - %s * interval '1 second'
                    OR r.state = 'running' AND r.expires_at <= clock_timestamp() - %s * interval '1 second')
                    AND NOT EXISTS (
                        SELECT 1 FROM qbt_workers w
                        WHERE w.build = r.build AND w.last_seen > clock_timestamp() - %s * interval '1 second'
                    )
                FOR UPDATE SKIP LOCKED
            )
            UPDATE qbt_runs r SET state = 'failed',
                error = 'QBT build ' || left(stranded.build, 12) || ' is no longer deployed',
                error_class = 'build_unavailable',
                finished_at = CASE WHEN stranded.state = 'running' THEN stranded.expires_at ELSE clock_timestamp() END,
                attempt = NULL, expires_at = NULL, run_progress = NULL
            FROM stranded WHERE r.id = stranded.id RETURNING r.id, r.project_id
        """, (grace, grace, grace)).fetchall()
    for row in failed:
        log_run(logging.WARNING, "failed", row, "build_unavailable")


def lock_attempt(db, run):
    # Check the expiry after taking the lock, so time spent waiting for a row
    # cannot let an expired owner renew or finish.
    return db.execute("""
        SELECT id FROM qbt_runs WHERE id = %s AND attempt = %s AND state = 'running'
        FOR UPDATE
    """, (run["id"], run["attempt"])).fetchone() is not None


def renew(run, lease, *, timeout=RENEW_TIMEOUT_SECONDS, progress=None):
    with connect(timeout=timeout) as db:
        # Bound the ownership check even if another transaction holds the row.
        db.execute("SELECT set_config('statement_timeout', %s, true)",
                   (f"{max(1, math.ceil(timeout * 1000))}ms",))
        db.execute("UPDATE qbt_workers SET last_seen = clock_timestamp() WHERE id = %s", (WORKER_ID,))
        if not lock_attempt(db, run):
            return False
        return db.execute("""
            UPDATE qbt_runs SET expires_at = clock_timestamp() + %s * interval '1 second',
                run_progress = COALESCE(%s, run_progress)
            WHERE id = %s AND expires_at > clock_timestamp()
        """, (lease, Jsonb(progress) if progress is not None else None, run["id"])).rowcount == 1


def read_progress(path):
    # The CLI replaces one small file. A legacy or interrupted CLI may leave no snapshot.
    try:
        with path.open("rb") as stream:
            snapshot = json.loads(stream.read(1024))
    except (OSError, ValueError):
        return None
    if not isinstance(snapshot, dict):
        return None
    stage, work = snapshot.get("stage"), snapshot.get("work")
    if stage == "rendering":
        return {"stage": stage}
    if stage == "simulating" and isinstance(work, dict):
        unit, completed, total = (work.get(key) for key in ("unit", "completed", "total"))
        if (unit in ("bars", "portfolios", "windows", "trials") and type(completed) is int and type(total) is int
                and 0 <= completed <= total <= 2**53 - 1 and total > 0
                and (completed < total or unit == "trials")):
            return {"stage": stage, "unit": unit, "completed": completed, "total": total}
    return None


class AttemptTimeout(BaseException):
    """Interrupt I/O without HTTP SDK Exception handlers converting it to a retry."""


class DrainExpired(BaseException):
    """Stop the worker without publishing a failure or releasing ownership early."""


class Drain:
    def __init__(self, budget):
        self.budget = budget
        self.deadline = None
        self.active_deadline = None
        self.transitioning = False

    def stop(self, _signum, _frame):
        if self.deadline is not None:
            return  # Repeated SIGTERM must not extend (or bypass) the budget.
        self.deadline = time.monotonic() + self.budget
        # If a claim is in flight, finish that round trip and process any
        # returned lease inside the drain budget. Do not spend a retry solely
        # because shutdown landed between COMMIT and attempt setup.
        if self.active_deadline is not None and not self.transitioning:
            self.arm()

    def cap(self):
        drain = self.deadline
        active = self.active_deadline
        if drain is not None and drain <= active:
            return drain, DrainExpired()
        return active, AttemptTimeout("Worker attempt timed out")

    def arm(self):
        while True:
            before = self.deadline
            deadline, error = self.cap()
            seconds = deadline - time.monotonic()
            if seconds <= 0:
                raise error
            signal.setitimer(signal.ITIMER_REAL, seconds)
            if self.deadline == before:
                return
            # SIGTERM may have shortened the cap during setitimer. Never
            # leave the original, longer timer in place in that case.

    def expired(self, *_):
        # The previous timer may already have queued SIGALRM when teardown
        # begins. A late alarm is not evidence that an attempt expired.
        if self.transitioning or self.active_deadline is None:
            return
        self.arm()


def remaining_time(deadline, ceiling=None):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise AttemptTimeout("Worker attempt timed out")
    return remaining if ceiling is None else min(remaining, ceiling)


@contextmanager
def attempt_alarm(deadline, drain=None):
    """Interrupt synchronous I/O in the Linux service, even on a trickling response."""
    if not hasattr(signal, "setitimer") or current_thread() is not main_thread():
        yield
        return

    def expired(_signum, _frame):
        raise AttemptTimeout("Worker attempt timed out")

    if drain is None:
        previous = signal.signal(signal.SIGALRM, expired)
        try:
            signal.setitimer(signal.ITIMER_REAL, remaining_time(deadline))
            yield
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, previous)
        return

    # A main-thread signal mask doesn't cover pool/Timer threads. During
    # these transitions both Python handlers must leave the timer alone.
    drain.transitioning = True
    previous = signal.signal(signal.SIGALRM, drain.expired)
    try:
        drain.active_deadline = deadline
        drain.transitioning = False
        drain.arm()
        yield
    finally:
        drain.transitioning = True
        try:
            signal.setitimer(signal.ITIMER_REAL, 0)
        finally:
            drain.active_deadline = None
            signal.signal(signal.SIGALRM, previous)
            drain.transitioning = False


def set_statement_timeout(db, deadline):
    if deadline is not None:
        db.execute("SELECT set_config('statement_timeout', %s, true)",
                   (f"{max(1, math.ceil(remaining_time(deadline) * 1000))}ms",))


def simulate(run, work, settings, deadline):
    with connect(timeout=remaining_time(deadline)) as db:
        set_statement_timeout(db, deadline)
        dataset = db.execute(f"""
            SELECT csv, format, symbol, quote_currency, {storage.REFERENCE_FIELDS}
            FROM qbt_datasets WHERE project_id = %s AND id = %s
        """, (run["project_id"], run["dataset"])).fetchone()
    source = work / f"input.{dataset['format']}"
    source.write_bytes(storage.read_content(dataset, "csv"))
    renew_timeout = min(settings.heartbeat, RENEW_TIMEOUT_SECONDS)
    if not renew(run, settings.lease, timeout=remaining_time(deadline, renew_timeout)):
        return False

    progress_path = work / "progress.json"
    if "search" in run["options"]:
        spec = work / "spec.json"
        spec.write_text(json.dumps(run["resolved_spec"]["search"]))
        result = work / "search.json"
        cmd = [str(BINARY), "search", "--input", str(source), "--spec", str(spec),
               "--output", str(result), "--workers", "2"]
        if not execute_cli(run, settings, cmd, progress_path, deadline, renew_timeout):
            return False
        progress_path.unlink(missing_ok=True)
        if not renew(
            run, settings.lease, timeout=remaining_time(deadline, renew_timeout), progress={"stage": "rendering"},
        ):
            return False
        cmd = [str(BINARY), "search-report", "--input", str(result), "--output", str(work / "report.html")]
    else:
        manifest = work / "manifest.json"
        if run["resolved_spec"] is None:
            options = {**run["options"], "symbol": dataset["symbol"], "quote_currency": dataset["quote_currency"]}
            cmd = [str(BINARY), "run", "--save-manifest", str(manifest), *option_flags(options, work)]
        else:
            manifest.write_text(run["resolved_spec"]["manifest"])
            cmd = [str(BINARY), "replay", "--manifest", str(manifest)]
        cmd.extend(["--input", str(source), "--output", str(work / "report.html"),
                    "--summary", str(work / "summary.json")])
        if "windows" not in run["options"]:
            cmd.extend(["--ledger", str(work / "orders.csv"), "--equity", str(work / "equity.json")])
    if not execute_cli(run, settings, cmd, progress_path, deadline, renew_timeout):
        return False
    return renew(run, settings.lease, timeout=remaining_time(deadline, renew_timeout), progress={"stage": "publishing"})


def execute_cli(run, settings, cmd, progress_path, deadline, renew_timeout):
    if time.monotonic() >= deadline:
        raise subprocess.TimeoutExpired(cmd, settings.timeout)
    launch = cmd
    if sys.platform == "linux":
        launcher = Path(__file__).with_name("run_cli.py")
        launch = [sys.executable, str(launcher), str(os.getpid()), *cmd]

    last_progress = None
    with subprocess.Popen(
        launch, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, env=cli_environment(progress_path=progress_path),
    ) as proc:
        # A blocked database connection must not extend the subprocess timeout.
        alarm = Timer(max(0, deadline - time.monotonic()), proc.kill)
        alarm.daemon = True
        alarm.start()
        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(cmd, settings.timeout)
                try:
                    _, stderr = proc.communicate(timeout=min(remaining, settings.heartbeat))
                    break
                except subprocess.TimeoutExpired:
                    if time.monotonic() >= deadline:
                        raise subprocess.TimeoutExpired(cmd, settings.timeout) from None
                    progress = read_progress(progress_path)
                    update = progress if progress != last_progress else None
                    if not renew(run, settings.lease, timeout=remaining_time(deadline, renew_timeout), progress=update):
                        return False
                    if progress is not None:
                        last_progress = progress
            if time.monotonic() >= deadline:
                raise subprocess.TimeoutExpired(cmd, settings.timeout)
            if proc.returncode:
                raise ValueError(stderr.decode(errors="replace")[-2000:] or f"QBT exited {proc.returncode}")
            return True
        finally:
            alarm.cancel()
            alarm.join()
            if proc.poll() is None:
                proc.kill()
                proc.communicate()


def stage_run_artifacts(db, store, run, work, names, settings, deadline):
    keys = storage.artifact_keys(db, run["project_id"], run["id"], run["attempt"], names)
    references = {}
    for name, key in keys.items():
        if settings:
            renew_timeout = min(settings.heartbeat, RENEW_TIMEOUT_SECONDS)
            if not renew(run, settings.lease, timeout=remaining_time(deadline, renew_timeout)):
                return None
        set_statement_timeout(db, deadline)
        references[name] = storage.stage(db, store, key, (work / name).read_bytes(), ARTIFACTS[name], attachment=name)
    return references


def finish(run, work, error=None, *, error_class=None, settings=None, deadline=None):
    if deadline is None and settings is not None:
        deadline = time.monotonic() + settings.timeout
    if "search" in run["options"]:
        names = ("report.html", "search.json")
    elif "windows" in run["options"]:
        names = ("report.html", "summary.json", "manifest.json")
    else:
        names = STANDARD_ARTIFACTS
    store = storage.configured_store() if error is None else None
    with connect(timeout=remaining_time(deadline) if deadline is not None else None) as db, db.transaction():
        set_statement_timeout(db, deadline)
        if store is not None:
            references = stage_run_artifacts(db, store, run, work, names, settings, deadline)
            if references is None:
                return False
        set_statement_timeout(db, deadline)
        if not lock_attempt(db, run):
            return False
        current = db.execute("""
            UPDATE qbt_runs SET state = %s, error = %s, error_class = %s, finished_at = clock_timestamp(),
                attempt = NULL, expires_at = NULL, run_progress = NULL
            WHERE id = %s AND expires_at > clock_timestamp() RETURNING id
        """, ("failed" if error is not None else "succeeded", error, error_class, run["id"])).fetchone()
        if current is None:
            return False
        if store is not None:
            with db.cursor() as cursor:
                cursor.executemany(f"""
                    INSERT INTO qbt_artifacts (run_id, name, {storage.REFERENCE_FIELDS}) VALUES (%s, %s, %s, %s, %s)
                """, [(run["id"], name, *ref) for name, ref in references.items()])
        elif error is None:
            for name in names:
                db.execute("INSERT INTO qbt_artifacts (run_id, name, content) VALUES (%s, %s, %s)",
                           (run["id"], name, (work / name).read_bytes()))
        if deadline is not None:
            remaining_time(deadline)
        return True


def process(run, settings, drain=None):
    def report_failure(error, error_class):
        # Only a short fenced status update may outlive the work budget.
        cleanup_deadline = time.monotonic() + FAILURE_WRITE_TIMEOUT_SECONDS
        try:
            with attempt_alarm(cleanup_deadline, drain):
                recorded = finish(run, None, str(error), error_class=error_class, deadline=cleanup_deadline)
        except (AttemptTimeout, OperationalError, QueryCanceled):
            # Leave ownership to expire naturally if PostgreSQL cannot record the result.
            log_run(logging.WARNING, "failure_write_unavailable", run, error_class)
            return
        log_run(logging.WARNING, "failed" if recorded else "lost_lease", run, error_class if recorded else None)

    error_class = "worker_io"
    try:
        deadline = time.monotonic() + settings.timeout
        # Own the scratch directory before arming the timer and disarm it
        # before recursive cleanup; the deadline still starts before setup.
        with tempfile.TemporaryDirectory() as tmp, attempt_alarm(deadline, drain):
            work = Path(tmp)
            if not simulate(run, work, settings, deadline):
                log_run(logging.WARNING, "lost_lease", run)
                return
            error_class = "publication"
            if finish(run, work, settings=settings, deadline=deadline):
                log_run(logging.INFO, "published", run)
            else:
                log_run(logging.WARNING, "lost_lease", run)
    except storage.StorageError as exc:
        # Let the lease expire so a transient storage failure can be retried.
        log_run(logging.WARNING, "storage_retry", run, **exc.log_details())
    except (AttemptTimeout, subprocess.TimeoutExpired) as exc:
        report_failure(exc, "execution_timeout")
    except ValueError as exc:
        report_failure(exc, "engine_error")
    except OSError as exc:
        report_failure(exc, error_class)


def step(build, settings, reconcile_now=True, drain=None):
    if drain is not None and drain.deadline is not None:
        return False
    if reconcile_now:
        reconcile(build, settings.lease)
    if drain is not None and drain.deadline is not None:
        return False
    run = claim(build, settings.lease)
    if run is None:
        return False
    try:
        process(run, settings, drain)
    except DrainExpired:
        log_run(logging.WARNING, "drain_deadline_lease_left_to_expire", run)
        raise
    return True


def run_once(build, settings, reconcile_now=True, drain=None):
    try:
        return step(build, settings, reconcile_now, drain)
    except OperationalError as exc:
        # The lease expires if a database outage interrupts the attempt.
        LOGGER.warning("Worker database operation failed: %s", type(exc).__name__)
    except Exception:
        LOGGER.exception("Worker iteration failed")
    return False


def main():
    configure_logging(LOGGER)
    try:
        settings = Settings.from_environment()
    except ValueError as exc:
        raise SystemExit(str(exc)) from None
    drain = Drain(settings.drain)
    previous = signal.signal(signal.SIGTERM, drain.stop) if os.name == "posix" else None
    try:
        with database_pool(default_max=2, connect_timeout=5, required_capacity=2):
            initialize_runtime("qbt_worker")
            build = build_id()
            poller = Poller(settings, stop_requested=lambda: drain.deadline is not None)
            while drain.deadline is None:
                claimed = run_once(build, settings, poller.should_reconcile(), drain)
                if drain.deadline is None:
                    poller.wait(claimed)
    except DrainExpired:
        return DRAIN_EXPIRED_EXIT
    finally:
        if previous is not None:
            signal.signal(signal.SIGTERM, previous)


if __name__ == "__main__":
    raise SystemExit(main())
