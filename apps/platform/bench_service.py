"""Measure QBT API and workers on a private, disposable PostgreSQL/RustFS stack."""

import argparse
import hashlib
import json
import math
import os
import platform
import secrets
import signal
import socket
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from queue import Empty, SimpleQueue
from statistics import median
from tempfile import TemporaryDirectory
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

import psycopg
from botocore.config import Config
from psycopg.rows import dict_row

from observability import QUEUE_METRICS_SQL
from shared import LOCAL_PROJECT_ID, STANDARD_ARTIFACTS

ROOT = Path(__file__).resolve().parents[2]
LOOPBACK = "127.0.0.1"
BUCKET = "qbt-benchmark"
POLL_SECONDS = 0.25
WORKER_SETTINGS = {
    "QBT_WORKER_LEASE_SECONDS": "30",
    "QBT_WORKER_HEARTBEAT_SECONDS": "1",
    "QBT_WORKER_TIMEOUT_SECONDS": "300",
    "QBT_WORKER_IDLE_MAX_SECONDS": "2",
}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None


HTTP = build_opener(ProxyHandler({}), NoRedirect())


def http(port, path, *, data=None, media="application/json", status=200):
    if not path.startswith("/") or path.startswith("//"):
        raise ValueError("Expected relative API path")
    url = f"http://{LOOPBACK}:{port}{path}"
    request = Request(url, data=data, headers={"Content-Type": media, "X-QBT-Request": "1"})
    try:
        with HTTP.open(request, timeout=20) as response:
            if response.status != status:
                raise RuntimeError(f"Unexpected HTTP status {response.status}, wanted {status}")
            return response.read()
    except HTTPError as exc:
        # Only send requests to this sandbox, but don't echo arbitrary response bodies.
        exc.close()
        raise URLError(f"{path}: HTTP {exc.code}, wanted {status}") from None


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def file_digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def unused_ports(count):
    with ExitStack() as stack:
        sockets = [stack.enter_context(socket.socket()) for _ in range(count)]
        for sock in sockets:
            sock.bind((LOOPBACK, 0))
        return [sock.getsockname()[1] for sock in sockets]


def await_ready(probe, processes, label):
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        for proc in processes:
            if proc.poll() is not None:
                raise RuntimeError(f"{label} exited during startup: {proc.returncode}")
        try:
            if probe():
                return
        except (URLError, OSError, psycopg.OperationalError):
            pass
        time.sleep(0.1)
    raise RuntimeError(f"{label} did not become ready")


def stop(proc):
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


def spawn(stack, command, env, directory, name):
    with (directory / f"{name}.log").open("xb") as log:
        proc = subprocess.Popen(command, cwd=directory, env=env, stdout=log, stderr=subprocess.STDOUT)
    stack.callback(stop, proc)
    return proc


def measure_service(kind, port, target):
    """Invoke the real service entry points with local-only measurement hooks."""
    import shared

    def emit(**event):
        with Path(target).open("a") as out:
            out.write(json.dumps(event) + "\n")

    database_pool = shared.database_pool

    @contextmanager
    def pool_probe(**kwargs):
        with database_pool(**kwargs) as pool:
            try:
                yield pool
            finally:
                emit(kind="pool", values=pool.get_stats())

    shared.database_pool = pool_probe
    if kind == "api":
        import uvicorn

        uvicorn.run("api:app", host=LOOPBACK, port=port, log_level="warning")
        return

    import object_storage
    import worker

    run_id = None
    process = worker.process

    def measure_process(run, settings):
        nonlocal run_id
        run_id = str(run["id"])
        try:
            return process(run, settings)
        finally:
            run_id = None

    def timed(stage, function, size=lambda *_a, **_k: 0, output_size=lambda _r: 0):
        def measured(*args, **kwargs):
            start = time.perf_counter()
            result = function(*args, **kwargs)
            if run_id is not None:
                emit(kind="stage", run_id=run_id, stage=stage, seconds=time.perf_counter() - start,
                     bytes=size(*args, **kwargs) + output_size(result))
            return result
        return measured

    worker.process = measure_process
    object_storage.read_content = timed("dataset_object_read", object_storage.read_content, output_size=len)
    object_storage.stage = timed("artifact_stage", object_storage.stage, size=lambda *a, **_k: len(a[3]))
    worker.execute_cli = timed("cli", worker.execute_cli)
    worker.finish = timed("finish", worker.finish)
    worker.main()


def service(stack, directory, env, name, port):
    events = directory / f"{name}.jsonl"
    events.touch(exist_ok=False)
    code = ("import sys; from bench_service import measure_service; "
            "measure_service(sys.argv[1], int(sys.argv[2]), sys.argv[3])")
    proc = spawn(stack, [sys.executable, "-c", code, name.split("-")[0], str(port), str(events)],
                 {**env, "PYTHONPATH": str(Path(__file__).resolve().parent)}, directory, name)
    return proc, events


def distribution(values):
    values = sorted(values)
    if not values:
        raise ValueError("No observations")
    return {"samples": len(values), "min": values[0], "median": median(values),
            "p95": values[math.ceil(0.95 * len(values)) - 1], "max": values[-1]}


def host_rss(pid):
    try:
        # Keep the service PID separate from child Rust CLI memory.
        for line in (Path("/proc") / str(pid) / "status").read_text().splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1])
    except FileNotFoundError:
        pass
    return None


def seed_history(db, dataset, count):
    # History exercises the production aggregate, not object retention or tenant permissions.
    db.execute("""
        INSERT INTO qbt_runs(id, project_id, dataset, options, build, state, created_at,
                             first_started_at, finished_at, error_class, attempts)
        SELECT gen_random_uuid(), %s, %s, '{}'::jsonb, 'benchmark-history',
               CASE WHEN n %% 20 = 0 THEN 'failed' WHEN n %% 20 = 1 THEN 'cancelled' ELSE 'succeeded' END,
               t, t + interval '1 minute', t + interval '2 minutes',
               CASE WHEN n %% 20 = 0 THEN 'execution_timeout' END, 1
        FROM generate_series(1, %s) AS n
        CROSS JOIN LATERAL (SELECT statement_timestamp() - interval '1 day' - n * interval '1 second' AS t) h
    """, (LOCAL_PROJECT_ID, dataset, count))
    db.execute("ANALYZE qbt_runs")
    return {row["state"]: row["count"] for row in
            db.execute("SELECT state, count(*) FROM qbt_runs GROUP BY state")}


def collect_runs(port, payload, samples, interval, *, acknowledged=None):
    start = time.perf_counter()

    def submit(expected):
        began = time.perf_counter()
        run_id = json.loads(http(port, "/v1/runs", data=payload, status=202))["id"]
        receipt = run_id, began - expected, time.perf_counter() - began
        if acknowledged is not None:
            acknowledged.put(run_id)
        return receipt

    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = []
        for i in range(samples):
            due = start + i * interval
            time.sleep(max(0, due - time.perf_counter()))
            futures.append(pool.submit(submit, due))
        result = [f.result() for f in futures]
    if len({item[0] for item in result}) != samples:
        raise RuntimeError("The benchmark did not submit distinct runs")
    return result


def observe(db, port, count, processes, *, run_ids=(), acknowledged=None, submissions=None):
    observed_ids = set(run_ids)
    snapshot = {"rss_pid_max_kib": {}, "oldest_queued_seconds_max": 0.0, "client_connections_max": 0,
                "queued_max": 0}
    deadline = time.monotonic() + 330 + count * 5
    while time.monotonic() < deadline:
        if any(proc.poll() is not None for proc in processes.values()):
            raise RuntimeError("API or worker exited during benchmark")
        if submissions is not None and submissions.done():
            submissions.result()  # Propagate API failures promptly.
        if acknowledged is not None:
            while True:
                try:
                    observed_ids.add(acknowledged.get_nowait())
                except Empty:
                    break
        # The /metrics probe intentionally measures retained history. Keep
        # this separate observer on the acknowledged run primary keys only.
        runs = db.execute("""
            SELECT id, state, attempts,
                EXTRACT(EPOCH FROM (first_started_at - created_at))::float8 AS queue,
                EXTRACT(EPOCH FROM (finished_at - created_at))::float8 AS complete,
                EXTRACT(EPOCH FROM (finished_at - first_started_at))::float8 AS processing
            FROM qbt_runs WHERE id = ANY(%s::uuid[])
        """, (sorted(observed_ids),)).fetchall() if observed_ids else []
        if any(row["state"] in {"failed", "cancelled"} for row in runs):
            raise RuntimeError("Benchmark run failed or was cancelled")
        metrics = http(port, "/metrics").decode().splitlines()
        for metric, key in (("qbt_queue_oldest_seconds ", "oldest_queued_seconds_max"),
                            ('qbt_runs{state="queued"} ', "queued_max")):
            value = next(float(line.removeprefix(metric)) for line in metrics if line.startswith(metric))
            snapshot[key] = max(snapshot[key], value)
        connections = db.execute("""
            SELECT count(*) AS n FROM pg_stat_activity WHERE datname=current_database()
            AND backend_type='client backend' AND pid<>pg_backend_pid()
        """).fetchone()["n"]
        snapshot["client_connections_max"] = max(connections, snapshot["client_connections_max"])
        for name, proc in processes.items():
            rss = host_rss(proc.pid)
            if rss is not None:
                prev = snapshot["rss_pid_max_kib"].get(name, 0)
                snapshot["rss_pid_max_kib"][name] = max(prev, rss)
        if len(runs) == count and all(row["state"] == "succeeded" for row in runs):
            if any(row["attempts"] != 1 for row in runs):
                raise RuntimeError("Benchmark run retried; discard timing")
            return runs, snapshot
        time.sleep(POLL_SECONDS)
    raise RuntimeError("Timed out waiting for benchmark runs")


def artifact_hashes(port, run_id):
    run = json.loads(http(port, f"/v1/runs/{run_id}"))
    if set(run["artifacts"]) != set(STANDARD_ARTIFACTS):
        raise RuntimeError("Unexpected artifact set")
    return {name: digest(http(port, path)) for name, path in run["artifacts"].items()}


def clean_environment():
    # Keep only path/runtime locale settings, not AWS, PG, proxy or QBT application settings.
    return {k: v for k, v in os.environ.items() if k in {
        "PATH", "HOME", "LANG", "LC_ALL", "LD_LIBRARY_PATH", "FONTCONFIG_FILE", "FONTCONFIG_PATH",
        "PYTHONDONTWRITEBYTECODE",
    }}


def initialize_postgres(pg, directory, password, env):
    # Linux initdb reads the single password line from a pipe, not a credential file or argv.
    subprocess.run([pg / "initdb", "-D", directory / "db", "-U", "qbt", "--auth-local=trust",
                    "--auth-host=scram-sha-256", "--no-locale", "--encoding=UTF8", "--pwfile=/dev/stdin"],
                   input=password + "\n", text=True, stdout=subprocess.DEVNULL, env=env, check=True, timeout=60)


def run(args, directory):
    sys.path.insert(0, str(ROOT / "scripts"))
    from gen_fixture import generate

    fixture = directory / "fixture.csv"
    dataset_sha = generate(args.bars, args.seed, fixture)
    pg_port, s3_port, console_port, api_port = unused_ports(4)
    postgres_password = secrets.token_hex(24)
    storage_secret = secrets.token_hex(24)
    pg, rustfs = args.pg_bin, args.rustfs
    env = clean_environment()
    endpoint = f"http://{LOOPBACK}:{s3_port}"
    dsn = f"postgresql://qbt:{postgres_password}@{LOOPBACK}:{pg_port}/postgres?connect_timeout=2"
    storage = directory / "storage"
    storage.mkdir()
    initialize_postgres(pg, directory, postgres_password, env)
    with ExitStack() as stack:
        postgres = spawn(stack, [pg / "postgres", "-D", directory / "db", "-h", LOOPBACK, "-p", str(pg_port),
                                 "-k", "", "-c", "max_connections=64"], env, directory, "postgres")
        aws = {"AWS_ACCESS_KEY_ID": "qbt-benchmark", "AWS_SECRET_ACCESS_KEY": storage_secret,
               "AWS_DEFAULT_REGION": "us-east-1", "AWS_EC2_METADATA_DISABLED": "true",
               "NO_PROXY": LOOPBACK, "AWS_CONFIG_FILE": os.devnull,
               "AWS_SHARED_CREDENTIALS_FILE": os.devnull}
        rustfs_process = spawn(stack, [rustfs, "server", "--address", f"{LOOPBACK}:{s3_port}",
                                      "--console-address", f"{LOOPBACK}:{console_port}", storage],
                               {**env, "RUSTFS_ACCESS_KEY": aws["AWS_ACCESS_KEY_ID"],
                                "RUSTFS_SECRET_KEY": storage_secret}, directory, "rustfs")

        def pg_ready():
            with psycopg.connect(dsn) as conn:
                return conn.execute("SELECT 1").fetchone()

        await_ready(pg_ready, [postgres], "PostgreSQL")
        await_ready(lambda: http(s3_port, "/health") is not None, [rustfs_process], "RustFS")
        import boto3

        client = boto3.client("s3", endpoint_url=endpoint, region_name="us-east-1",
                              aws_access_key_id=aws["AWS_ACCESS_KEY_ID"], aws_secret_access_key=storage_secret,
                              aws_session_token=None, config=Config(proxies={}, s3={"addressing_style": "path"},
                                                                   connect_timeout=3, read_timeout=5))
        client.create_bucket(Bucket=BUCKET)
        db = stack.enter_context(psycopg.connect(dsn, row_factory=dict_row, autocommit=True))
        app_env = {**env, **aws, "DATABASE_URL": dsn, "QBT_OBJECT_ENDPOINT": endpoint, "QBT_OBJECT_BUCKET": BUCKET,
                   "QBT_BINARY": str(args.qbt), "QBT_SHARED_ACCESS": "0", "QBT_DB_POOL_MIN": "1",
                   "QBT_DB_POOL_MAX": str(args.pool_max), "QBT_DB_POOL_WAIT_SECONDS": "2",
                   "QBT_MAX_ACTIVE_RUNS_PER_PROJECT": str(max(10, args.runs)),
                   "RAYON_NUM_THREADS": "2", **WORKER_SETTINGS}
        with ExitStack() as services:
            api, api_events = service(services, directory, app_env, "api", api_port)
            await_ready(lambda: http(api_port, "/readyz"), [api], "API")
            dataset = json.loads(http(api_port, "/v1/datasets", data=fixture.read_bytes(),
                                      media="text/csv", status=201))["id"]
            # Capture the query against just the seeded distribution, before any load is submitted.
            history = seed_history(db, dataset, args.retained)
            plan = db.execute("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + QUEUE_METRICS_SQL).fetchone()["QUERY PLAN"]
            workers = {f"worker-{i}": service(services, directory, app_env, f"worker-{i}", api_port)
                       for i in range(args.workers)}
            processes = {"api": api, **{name: proc for name, (proc, _) in workers.items()}}
            payload = json.dumps({"dataset": dataset, "options": {"strategy": "DCA", "capital": 1000}}).encode()
            reference_id = collect_runs(api_port, payload, 1, 0)[0][0]
            observe(db, api_port, 1, processes, run_ids=(reference_id,))
            reference = artifact_hashes(api_port, reference_id)
            with ThreadPoolExecutor(max_workers=1) as scheduler:
                acknowledged = SimpleQueue()
                pending = scheduler.submit(collect_runs, api_port, payload, args.runs, args.interval,
                                           acknowledged=acknowledged)
                rows, sampled = observe(db, api_port, args.runs, processes, acknowledged=acknowledged,
                                        submissions=pending)
                submitted = pending.result()
            ids = {row[0] for row in submitted}
            if ids != {str(row["id"]) for row in rows}:
                raise RuntimeError("Observed runs do not match submission receipts")
            for run_id in ids:
                if artifact_hashes(api_port, run_id) != reference:
                    raise RuntimeError("Concurrent run differed from single-run artifact hashes")
        events = {name: [json.loads(line) for line in path.read_text().splitlines()]
                  for name, path in {"api": api_events, **{n: p for n, (_, p) in workers.items()}}.items()}
        pools = {}
        stages = {}
        for name, readings in events.items():
            stats = [e["values"] for e in readings if e["kind"] == "pool"]
            if len(stats) != 1:
                raise RuntimeError(f"Missing final pool statistics for {name}")
            pools[name] = stats[0]
            for event in readings:
                if event.get("run_id") in ids:
                    stages.setdefault(event["stage"], []).append(event)
        expected = {"dataset_object_read": args.runs, "cli": args.runs, "finish": args.runs,
                    "artifact_stage": args.runs * len(STANDARD_ARTIFACTS)}
        if {key: len(events) for key, events in stages.items()} != expected:
            raise RuntimeError("Incomplete stage measurements")
        return {
            "history": history, "queue_metrics_explain": plan, "sampled_peaks": sampled,
            "pool_counters_including_warmup_and_verification": pools,
            "stages": {key: {"seconds": distribution([e["seconds"] for e in events]),
                             "bytes": sum(e["bytes"] for e in events)} for key, events in stages.items()},
            "run_seconds": {key: distribution([row[key] for row in rows])
                            for key in ("queue", "complete", "processing")},
            "worker_elapsed_seconds_per_1000_input_bars": (
                sum(row["processing"] for row in rows) * 1000 / (args.runs * args.bars)
            ),
            "submit_http_seconds": distribution([row[2] for row in submitted]),
            "submit_schedule_delay_seconds": distribution([row[1] for row in submitted]),
            "postgres_version": db.execute("SHOW server_version").fetchone()["server_version"],
            "artifact_sha256": reference, "dataset_sha256": dataset_sha,
        }


def linux_cpu_model():
    for line in Path("/proc/cpuinfo").read_text().splitlines():
        key, _, model = line.partition(":")
        if key.strip() == "model name":
            return model.strip()
    return None


def parser():
    cli = argparse.ArgumentParser(description=__doc__)
    for name in ("qbt", "pg-bin", "rustfs", "out"):
        cli.add_argument(f"--{name}", type=Path, required=True)
    for name, default in (("bars", 20000), ("runs", 20), ("retained", 10000), ("workers", 2),
                          ("pool-max", 2), ("seed", 1)):
        cli.add_argument(f"--{name}", type=int, default=default)
    cli.add_argument("--interval", type=float, default=0.25, help="seconds between submissions")
    return cli


def main():
    cli = parser()
    args = cli.parse_args()
    if (sys.platform != "linux" or not 2 <= args.bars <= 100000 or not 1 <= args.runs <= 100
            or not 1 <= args.retained <= 1000000 or not 1 <= args.workers <= 8 or not 2 <= args.pool_max <= 6
            or not 0 <= args.interval <= 5):
        cli.error("requires Linux; bars 2..100000, runs 1..100, retained 1..1000000, "
                  "workers 1..8, pool-max 2..6 and interval 0..5")
    for field in ("qbt", "pg_bin", "rustfs", "out"):
        setattr(args, field, getattr(args, field).resolve())
    if args.out.exists():
        cli.error("report already exists")
    if not args.out.parent.is_dir():
        cli.error("report parent directory does not exist")
    meta = {
        "schema": "qbt.service-benchmark/1",
        "measured_at": datetime.now(timezone.utc).isoformat(),
        "platform": platform.platform(),
        "python": platform.python_version(),
        "cpu_count": os.cpu_count(),
        "cpu_model": linux_cpu_model(),
        "host_memory_kib": int(Path("/proc/meminfo").read_text().splitlines()[0].split()[1]),
        "cpu_affinity": sorted(os.sched_getaffinity(0)),
        "revision": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(),
        "git_dirty": bool(subprocess.check_output(["git", "status", "--porcelain"], cwd=ROOT)),
        "executables_sha256": {"qbt": file_digest(args.qbt), "rustfs": file_digest(args.rustfs),
                               "postgres": file_digest(args.pg_bin / "postgres")},
        "workload": {k: v for k, v in vars(args).items() if not isinstance(v, Path)},
        "poll_seconds": POLL_SECONDS,
        "worker_settings": WORKER_SETTINGS,
    }
    # Do not let the operator's AWS profile or configuration affect the local probe.
    env = clean_environment()
    os.environ.clear()
    os.environ.update(env, AWS_CONFIG_FILE=os.devnull, AWS_SHARED_CREDENTIALS_FILE=os.devnull,
                      AWS_EC2_METADATA_DISABLED="true", AWS_MAX_ATTEMPTS="1")
    def terminate(signum, _frame):
        raise SystemExit(128 + signum)

    previous = signal.signal(signal.SIGTERM, terminate)
    try:
        with TemporaryDirectory(prefix="qbt-service-bench-") as work:
            result = run(args, Path(work))
    finally:
        signal.signal(signal.SIGTERM, previous)
    with args.out.open("x") as report:
        json.dump({**meta, **result}, report, indent=2, sort_keys=True)
        report.write("\n")


if __name__ == "__main__":
    main()
