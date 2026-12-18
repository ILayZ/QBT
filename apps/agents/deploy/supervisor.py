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

from ..runtime import (
    ControlPathUnavailable,
    GuardError,
    LeaseLost,
    ModelStopReason,
    Observation,
    PaperRuntime,
    SessionConfig,
    restart_braked,
)
from .fake_venue import FakeVenue

CONFIG = SessionConfig("TEST", Decimal("100"), Decimal("10"))
LEASE_TTL = 12
POLL_SECONDS = 1.0
CRASH_AFTER_ACCEPT = 73
FIRST_BAR = "fake-first-bar"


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
    return Observation(FIRST_BAR, datetime.now(timezone.utc), {"source": "synthetic closed bar", "close": "10"})


def prepare(runtime: PaperRuntime, session: str):
    runtime.initialize()
    runtime.create_session(session, CONFIG)


def beat(path: Path, paused: bool, *, braked: bool = False,
         model_health_available: bool = False, model_stop_reason: str | None = None,
         model_sample_epoch: float | None = None):
    model_health_available = model_health_available and (
        type(model_sample_epoch) in (float, int)
        and 0 <= time.time() - model_sample_epoch < LEASE_TTL
        and (model_stop_reason is None or model_stop_reason in tuple(ModelStopReason))
    )
    if not model_health_available:
        model_stop_reason = model_sample_epoch = None
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({
        "beat_epoch": time.time(), "mode": "fake-paper", "paused": paused, "restart_braked": braked,
        "model_health_available": model_health_available, "model_stop_reason": model_stop_reason,
        "model_sample_epoch": model_sample_epoch,
    }))
    tmp.replace(path)


def health_report(path: Path, now: float | None = None) -> dict:
    report = {"heartbeat_fresh": False, "runtime_healthy": False,
              "model_health_available": False, "model_stop_reason": None}
    try:
        current = time.time() if now is None else now
        result = json.loads(path.read_text())
        if result["mode"] != "fake-paper" or not 0 <= current - result["beat_epoch"] < LEASE_TTL:
            return report
        report.update(heartbeat_fresh=True, runtime_healthy=result.get("restart_braked") is False)
        sample_epoch = result.get("model_sample_epoch")
        if (result.get("model_health_available") is True and type(sample_epoch) in (float, int)
                and 0 <= current - sample_epoch < LEASE_TTL):
            reason = result.get("model_stop_reason")
            if reason is None or reason in tuple(ModelStopReason):
                report.update(model_health_available=True, model_stop_reason=reason)
    except (OSError, KeyError, TypeError, ValueError):
        pass
    return report


def healthy(path: Path, now: float | None = None) -> bool:
    # Preserve the existing restart/liveness policy. Model stoppage is reported
    # independently; restarting a worker does not recover unknown spend.
    return health_report(path, now)["runtime_healthy"]


def supervise(runtime: PaperRuntime, directory: Path, session: str):
    directory.mkdir(parents=True, exist_ok=True)
    prepare(runtime, session)
    with runtime.worker_run(session) as worker:
        _supervise_worker(runtime, directory, session, worker)


def _supervise_worker(runtime, directory, session, worker):
    marker = directory / "heartbeat.json"
    marker.unlink(missing_ok=True)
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
            worker.check()
            try:
                if lease is None:
                    lease = runtime.claim(session, owner, LEASE_TTL)
                else:
                    runtime.heartbeat(lease, LEASE_TTL)
                runtime.reconcile(lease, venue)
                # Active state only (#277): the poll never reads terminal
                # history. The session queues its one synthetic order once;
                # observation_seen() replaces the old "no orders at all" check.
                snapshot = runtime.active_status(session)
                if (not snapshot["paused"] and not snapshot["active_orders"]
                        and not runtime.observation_seen(session, FIRST_BAR)):
                    try:
                        runtime.queue(lease, observation(), "buy", Decimal("1"), Decimal("10"))
                    except GuardError:
                        # An operator pause between status and queue is normal.
                        if not runtime.active_status(session)["paused"]:
                            raise
                runtime.dispatch_one(lease, venue)
                current = runtime.active_status(session)
                beat(marker, current["paused"], braked=restart_braked(current))
            except LeaseLost:
                lease = None
                marker.unlink(missing_ok=True)
            except ControlPathUnavailable:
                # A bounded database wait expired (#277). Report unhealthy and
                # retry on the next poll; the lease, if held, still fences work.
                marker.unlink(missing_ok=True)
            stopped.wait(POLL_SECONDS)
    finally:
        marker.unlink(missing_ok=True)
        if lease is not None:
            try:
                runtime.release(lease)
            except LeaseLost:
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
    require(runtime.order(session, cid)["state"] == "uncertain", "dispatch marker was not durable")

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
        snap = runtime.order_status(session, cid)
        require(
            snap["order"]["state"] == "filled"
            and Decimal(str(snap["cash"])) == Decimal("90")
            and Decimal(str(snap["position"])) == Decimal("1"),
            "reconciled order or balance differs",
        )
        runtime.set_paused(session, True)
        require(runtime.active_status(session)["paused"], "operator pause did not persist")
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
