"""Private, network-free fake supervisor and operator commands."""

import argparse
import json
import os
import signal
import subprocess
import sys
import time
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from threading import Event
from urllib.parse import quote
from uuid import uuid4

from ..runtime import GuardError, LeaseLost, Observation, PaperRuntime, SessionConfig
from .fake_venue import FakeVenue

CONFIG = SessionConfig("TEST", Decimal("100"), Decimal("10"))
LEASE_TTL = 12
POLL_SECONDS = 1.0
CRASH_AFTER_ACCEPT = 73


def state_dir() -> Path:
    return Path(os.environ.get("QBT_AGENTS_STATE_DIR", "/var/lib/qbt-agents"))


def runtime_dsn() -> str:
    local = os.environ.get("QBT_AGENTS_LOCAL_TEST_DSN")
    if local:
        # The local testing override can never appear in the Compose file.
        return local
    host = os.environ.get("QBT_AGENTS_DB_HOST", "agents-db")
    if host != "agents-db":
        raise RuntimeError("unexpected private database host")
    secret_path = os.environ.get("QBT_AGENTS_DB_PASSWORD_FILE", "/run/secrets/agents_db_password")
    password = Path(secret_path).read_text().rstrip("\r\n")
    if not password or any(ch.isspace() for ch in password):
        raise RuntimeError("invalid database secret file")
    return f"postgresql://qbt_agents:{quote(password, safe='')}@agents-db/qbt_agents?connect_timeout=3"


def observation() -> Observation:
    return Observation("fake-first-bar", datetime.now(timezone.utc), {"source": "synthetic closed bar", "close": "10"})


def prepare(runtime: PaperRuntime, session: str):
    runtime.initialize()
    runtime.create_session(session, CONFIG)


def beat(path: Path, paused: bool):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"beat_epoch": time.time(), "mode": "fake-paper", "paused": paused}))
    tmp.replace(path)


def healthy(path: Path, now: float | None = None) -> bool:
    try:
        current = time.time() if now is None else now
        result = json.loads(path.read_text())
        return result["mode"] == "fake-paper" and 0 <= current - result["beat_epoch"] < LEASE_TTL
    except (OSError, KeyError, TypeError, ValueError):
        return False


def supervise(runtime: PaperRuntime, directory: Path, session: str):
    directory.mkdir(parents=True, exist_ok=True)
    marker = directory / "heartbeat.json"
    marker.unlink(missing_ok=True)
    prepare(runtime, session)
    # Restart-then-pause brake (#218-B1): a previous run that never exited
    # cleanly counts as one durable failure here, and this run's abnormal
    # exit counts in the except path below. The counter lives in Postgres,
    # so restarting the process cannot reset it. Best-effort only: a
    # database outage must not mask the supervisor's own startup failure.
    try:
        runtime.note_worker_start(session)
    except Exception:
        pass
    venue = FakeVenue(directory / "supervisor-venue.sqlite")
    owner = f"supervisor-{uuid4().hex}"
    stopped = Event()

    def stop(_signal, _frame):
        stopped.set()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    lease = None
    try:
        while not stopped.is_set():
            try:
                if lease is None:
                    lease = runtime.claim(session, owner, LEASE_TTL)
                else:
                    runtime.heartbeat(lease, LEASE_TTL)
                runtime.reconcile(lease, venue)
                snapshot = runtime.status(session)
                if not snapshot["paused"] and not snapshot["orders"]:
                    try:
                        runtime.queue(lease, observation(), "buy", Decimal("1"), Decimal("10"))
                    except GuardError:
                        # An operator pause between status and queue is normal.
                        if not runtime.status(session)["paused"]:
                            raise
                runtime.dispatch_one(lease, venue)
                paused = runtime.status(session)["paused"]
                beat(marker, paused)
                if not paused:
                    # A healthy iteration resets the consecutive-failure
                    # counter; only abnormal exits accumulate towards pause.
                    try:
                        runtime.record_worker_success(session)
                    except Exception:
                        pass
            except LeaseLost:
                lease = None
                marker.unlink(missing_ok=True)
            except Exception:
                # Record the abnormal exit durably, then die so the process
                # supervisor restarts us; the pause decision is made in
                # Postgres, not in this process's memory.
                try:
                    runtime.record_worker_failure(session, reason="supervisor_error")
                except Exception:
                    pass
                raise
            stopped.wait(POLL_SECONDS)
    finally:
        marker.unlink(missing_ok=True)
        if lease is not None:
            try:
                runtime.release(lease)
            except LeaseLost:
                pass
        try:
            runtime.note_worker_exit(session)
        except Exception:
            pass


class CrashAfterAcceptVenue(FakeVenue):
    def submit(self, order):
        # Commit the independent venue fill, then die before the local ACK.
        super().submit(order)
        os._exit(CRASH_AFTER_ACCEPT)


class DrillFailure(RuntimeError):
    """Fixed, non-sensitive diagnostic from the synthetic drill only."""


def drill_child(runtime: PaperRuntime, venue_db: Path, session: str):
    lease = runtime.claim(session, "crash-worker", 3)
    runtime.dispatch_one(lease, CrashAfterAcceptVenue(venue_db))
    raise DrillFailure("required crash did not occur")


def require(ok: bool, message: str):
    if not ok:
        raise DrillFailure(message)


def drill(runtime: PaperRuntime, directory: Path) -> dict:
    """One forced restart and operator pause on an isolated fake account."""
    session = "drill-" + uuid4().hex
    directory.mkdir(parents=True, exist_ok=True)
    vdb = directory / (session + ".sqlite")
    prepare(runtime, session)
    a = runtime.claim(session, "seed-worker")
    cid = runtime.queue(a, observation(), "buy", Decimal("1"), Decimal("10"))
    runtime.release(a)
    child = subprocess.run(
        [sys.executable, "-m", "apps.agents.deploy.supervisor", "--session", session, "drill-child", str(vdb)],
        timeout=15,
        check=False,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    require(
        child.returncode == CRASH_AFTER_ACCEPT,
        f"worker did not crash after venue acceptance (child exit {child.returncode})",
    )
    fake = FakeVenue(vdb)
    require(fake.counters() == (1, 1), "expected exactly one venue fill and one submit")
    require(runtime.status(session)["orders"][0]["state"] == "uncertain", "dispatch marker was not durable")

    deadline = time.monotonic() + 8
    while True:
        try:
            b = runtime.claim(session, "replacement-worker")
            break
        except LeaseLost:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.1)
    try:
        runtime.reconcile(b, fake)
        require(runtime.dispatch_one(b, fake) is None, "restart submitted a duplicate order")
        snap = runtime.status(session)
        require(
            snap["orders"][0]["state"] == "filled"
            and Decimal(str(snap["cash"])) == Decimal("90")
            and Decimal(str(snap["position"])) == Decimal("1"),
            "reconciled order or balance differs",
        )
        runtime.set_paused(session, True)
        require(runtime.status(session)["paused"], "operator pause did not persist")
        try:
            obs = Observation("paused-test", datetime.now(timezone.utc), {"source": "synthetic"})
            runtime.queue(b, obs, "buy", Decimal("1"), Decimal("10"))
        except LeaseLost:
            raise
        except GuardError:
            pass
        else:
            raise DrillFailure("paused session accepted an order")
        require(runtime.dispatch_one(b, fake) is None, "pause did not block dispatch")
        fills, submits = fake.counters()
        require(fills == submits == 1, "unexpected venue activity")
        return {
            "mode": "fake-paper",
            "session": session,
            "client_order_id": cid,
            "forced_restart": True,
            "venue_fills": fills,
            "submit_attempts": submits,
            "pause_blocks_new_orders": True,
        }
    finally:
        runtime.release(b)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--session", default="private-fake-smoke")
    actions = parser.add_subparsers(dest="action", required=True)
    for name in ("supervise", "status", "health", "pause", "resume", "drill"):
        actions.add_parser(name)
    actions.add_parser("drill-child", help=argparse.SUPPRESS).add_argument("venue_db", type=Path)
    args = parser.parse_args()
    directory = state_dir()
    if args.action == "health":
        return 0 if healthy(directory / "heartbeat.json") else 1
    try:
        rt = PaperRuntime(runtime_dsn())
        if args.action == "supervise":
            supervise(rt, directory, args.session)
        elif args.action in ("pause", "resume"):
            rt.set_paused(args.session, args.action == "pause")
            print(json.dumps({"session": args.session, "paused": args.action == "pause"}))
        elif args.action == "status":
            print(json.dumps(rt.status(args.session), default=str, sort_keys=True))
        elif args.action == "drill":
            print(json.dumps(drill(rt, directory), sort_keys=True))
        else:
            drill_child(rt, args.venue_db, args.session)
    except DrillFailure as error:
        # Only the synthetic drill's deliberately fixed assertions reach this
        # path. Never expose child stderr or arbitrary runtime exception text.
        print(f"agents staging: drill failed: {error}", file=sys.stderr)
        return 1
    except Exception as error:
        # Status details are explicitly requested; errors never echo DSNs, paths, or secrets.
        print(f"agents staging: {type(error).__name__}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
