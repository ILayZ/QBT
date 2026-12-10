"""Exercise the paired PostgreSQL/RustFS backup contract on disposable services."""

import argparse
import base64
import hashlib
import json
import os
import shlex
import socket
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit
from urllib.request import Request, urlopen
from uuid import uuid4

import boto3
import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.rows import dict_row

from migrations import MIGRATION_LOCK, apply_migrations

ROOT = Path(__file__).resolve().parents[2]
LOCAL_PROJECT = "00000000-0000-0000-0000-000000000001"
FULL = {"equity.json", "manifest.json", "orders.csv", "report.html", "summary.json"}
WALK = {"manifest.json", "report.html", "summary.json"}


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def wait_for(check, description, processes=()):
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        for process in processes:
            assert process.poll() is None, f"Service exited while waiting for {description}"
        try:
            if result := check():
                return result
        except (URLError, TimeoutError):
            pass
        time.sleep(0.2)
    raise AssertionError(f"Timed out waiting for {description}")


def request(url, data=None, headers=None, status=200):
    req = Request(url, data=data, headers=headers or {})
    try:
        with urlopen(req, timeout=5) as response:
            actual, body = response.status, response.read()
    except HTTPError as e:
        actual, body = e.code, e.read()
    # Do not log full URLs: signed links carry temporary credentials.
    assert actual == status, (urlsplit(url).path, actual, status)
    return body


class Fixture:
    def __init__(self, path, admin, endpoint):
        conn = conninfo_to_dict(admin)
        loopback = {"127.0.0.1", "::1"}
        host = conn.get("host")
        if (
            host not in loopback | {"localhost"}
            or conn.get("hostaddr") not in loopback | {None}
            or urlsplit(endpoint).hostname not in loopback | {"localhost"}
        ):
            raise ValueError("Restore fixture requires disposable loopback PostgreSQL and S3 endpoints")
        # A libpq hostaddr (including via PGHOSTADDR) takes precedence over host.
        self.admin = make_conninfo(admin, hostaddr=conn.get("hostaddr") or (
            "127.0.0.1" if host == "localhost" else host
        ))
        self.path, self.endpoint = path, endpoint
        self.client = boto3.client("s3", endpoint_url=endpoint)
        self.cli = Path(os.environ["QBT_BINARY"]).resolve(strict=True)
        self.user = conn["user"]
        self.pg_helper = shlex.split(os.environ.get("QBT_TEST_PG_TOOLS_PREFIX", ""))
        self.http_headers = {}
        self.logs = []

    def sql(self, command, name):
        with psycopg.connect(self.admin, autocommit=True) as db:
            db.execute(sql.SQL(command).format(sql.Identifier(name)))

    def env(self, db, bucket, shared=True):
        return {
            **os.environ,
            "DATABASE_URL": make_conninfo(self.admin, dbname=db),
            "QBT_OBJECT_ENDPOINT": self.endpoint,
            "QBT_OBJECT_BUCKET": bucket,
            "QBT_SHARED_ACCESS": "1" if shared else "0",
            "QBT_BINARY": str(self.cli),
            "QBT_LOG_FORMAT": "text",
        }

    def provision_owner(self, db, bucket):
        base = [sys.executable, "apps/platform/manage_projects.py"]
        env = self.env(db, bucket, shared=False)
        owner = json.loads(subprocess.check_output([*base, "create-account"], env=env, cwd=ROOT))
        subprocess.run([*base, "bootstrap-owner", owner["account_id"]], check=True, env=env, cwd=ROOT,
                       stdout=subprocess.DEVNULL)
        self.http_headers = self.auth(owner)
        outsider = json.loads(subprocess.check_output([*base, "create-account"], env=env, cwd=ROOT))
        project = json.loads(subprocess.check_output(
            [*base, "create-project", "Other rehearsal tenant", outsider["account_id"]], env=env, cwd=ROOT,
        ))
        self.other_project, self.other_headers = project["project_id"], self.auth(outsider)

    @staticmethod
    def auth(account):
        token = base64.b64encode(f"{account['account_id']}:{account['token']}".encode()).decode()
        return {"Authorization": f"Basic {token}", "X-QBT-Request": "1"}

    @contextmanager
    def stack(self, label, db, bucket, *, worker=True):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        base = f"http://127.0.0.1:{port}"
        spec = {"api": [sys.executable, "-m", "uvicorn", "api:app", "--app-dir", "apps/platform",
                        "--host", "127.0.0.1", "--port", str(port)]}
        if worker:
            spec["worker"] = [sys.executable, "apps/platform/worker.py"]
        processes = []
        try:
            for name, cmd in spec.items():
                log = self.path / f"{label}-{name}.log"
                self.logs.append(log)
                with log.open("wb") as stream:
                    processes.append(subprocess.Popen(cmd, cwd=ROOT, env=self.env(db, bucket),
                                                      stdout=stream, stderr=subprocess.STDOUT))
            wait_for(lambda: request(base + "/readyz"), f"{label} readiness", processes)
            yield base
        finally:
            for proc in reversed(processes):
                if proc.poll() is None:
                    proc.terminate()
            for proc in reversed(processes):
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()

    def api(self, base, path, data=None, content_type="application/json", status=200, *, auth=None, **query):
        uri = urlsplit(path)
        assert not uri.scheme and not uri.netloc and uri.path.startswith("/v1/")
        args = parse_qs(uri.query)
        args.setdefault("project", [LOCAL_PROJECT])
        args.update(query)
        target = urlunsplit(("", "", uri.path, urlencode(args, doseq=True), ""))
        return request(
            base + target, data, {**(auth or self.http_headers), "Content-Type": content_type}, status,
        )

    def complete(self, base, run_id):
        def terminal():
            run = json.loads(self.api(base, f"/v1/runs/{run_id}"))
            assert run["state"] not in {"failed", "cancelled"}, (run_id, run["state"], run.get("error"))
            return run if run["state"] == "succeeded" else None
        return wait_for(terminal, f"run {run_id}")

    def artifact_hashes(self, base, run):
        return {name: digest(self.api(base, url)) for name, url in run["artifacts"].items()}

    def database_restore(self, source, target):
        env = {**os.environ, "PGCONNECT_TIMEOUT": "5"}
        def command(name, db, *flags):
            # In CI, use the utilities from the same Postgres image as the fixture.
            if self.pg_helper:
                return [*self.pg_helper, name, "--username", self.user, "--dbname", db, *flags]
            return [name, "--dbname", make_conninfo(self.admin, dbname=db), *flags]
        with (self.path / "backup.dump").open("w+b") as backup:
            start = time.monotonic()
            subprocess.run(command("pg_dump", source, "--format=custom"), stdout=backup, env=env, check=True)
            dump_seconds = time.monotonic() - start
            size = backup.tell()
            backup.seek(0)
            start = time.monotonic()
            subprocess.run(command("pg_restore", target, "--no-owner", "--no-privileges", "--single-transaction"),
                           stdin=backup, env=env, check=True)
            return {"dump_s": dump_seconds, "restore_s": time.monotonic() - start, "dump_bytes": size}

    def copy_and_verify_objects(self, source, target, dataset_hash):
        keys = [entry["Key"] for page in self.client.get_paginator("list_objects_v2").paginate(Bucket=source)
                for entry in page.get("Contents", [])]
        assert keys
        dataset_matched = False
        total_bytes = 0
        for key in keys:
            original = self.client.get_object(Bucket=source, Key=key)
            with original["Body"] as body:
                raw = body.read()
            total_bytes += len(raw)
            if f"/datasets/{LOCAL_PROJECT}/{dataset_hash}/" in key:
                assert digest(raw) == dataset_hash
                dataset_matched = True
            self.client.copy_object(Bucket=target, Key=key, CopySource={"Bucket": source, "Key": key})
            recovered = self.client.get_object(Bucket=target, Key=key)
            with recovered["Body"] as body:
                assert digest(body.read()) == digest(raw), key
        assert dataset_matched, "The backed-up dataset object was not found"
        return len(keys), total_bytes

    def migration_lock_probe(self, restored):
        dsn = make_conninfo(self.admin, dbname=restored)
        with (psycopg.connect(dsn) as holder,
              psycopg.connect(dsn, row_factory=dict_row) as migrator,
              ThreadPoolExecutor(max_workers=1) as pool):
            holder.execute("SELECT pg_advisory_xact_lock(%s)", (MIGRATION_LOCK,))

            def migrate():
                migrator.execute("SET LOCAL lock_timeout = '10s'")
                migrator.execute("SET LOCAL statement_timeout = '15s'")
                apply_migrations(migrator)
                migrator.commit()
                return time.monotonic()

            start = time.monotonic()
            task = pool.submit(migrate)

            def lock_observed():
                if task.done():
                    task.result()  # Propagate the original migration error before polling times out.
                    raise AssertionError("Migration completed without waiting for the fixture lock")
                return holder.execute(
                    "SELECT %s = ANY(pg_blocking_pids(%s))",
                    (holder.info.backend_pid, migrator.info.backend_pid),
                ).fetchone()[0]

            try:
                wait_for(lock_observed, "injected migration lock wait")
            finally:
                release = time.monotonic()
                holder.rollback()
            committed = task.result()
        return {"injected_wait_observed_s": release - start, "after_release_to_commit_s": committed - release}

    def tenant_canary(self, base, run_id):
        # The second tenant can access its own project, not the restored run or artifact.
        self.api(base, "/v1/runs", auth=self.other_headers, project=self.other_project)
        path = f"/v1/runs/{run_id}/artifacts/summary.json"
        self.api(base, path, auth=self.other_headers, status=404)
        self.api(base, path, auth=self.other_headers, project=self.other_project, status=404)
        self.api(base, path, auth=self.other_headers, project=self.other_project, link="true", status=404)

    def wrong_generation_probe(self, base, restored, bucket, run_id, expected_hash):
        with psycopg.connect(make_conninfo(self.admin, dbname=restored)) as db:
            key = db.execute(
                "SELECT object_key FROM qbt_artifacts WHERE run_id = %s AND name = 'summary.json'", (run_id,),
            ).fetchone()[0]
        with self.client.get_object(Bucket=bucket, Key=key)["Body"] as body:
            raw = body.read()
        assert raw and digest(raw) == expected_hash
        path = f"/v1/runs/{run_id}/artifacts/summary.json"
        # Another generation can have identical bytes. It must not be used by a reader
        # when the exact immutable generation referenced by the restored DB is absent.
        sibling = key.rsplit("/", 2)[0] + f"/{uuid4()}/summary.json"
        self.client.put_object(Bucket=bucket, Key=sibling, Body=raw)
        try:
            self.client.delete_object(Bucket=bucket, Key=key)
            self.api(base, path, status=503)
            # Same-length corruption at the referenced key exercises SHA-256, not size.
            self.client.put_object(Bucket=bucket, Key=key, Body=bytes([raw[0] ^ 1]) + raw[1:])
            self.api(base, path, status=503)
        finally:
            self.client.put_object(Bucket=bucket, Key=key, Body=raw)
            self.client.delete_object(Bucket=bucket, Key=sibling)
        assert digest(self.api(base, path)) == expected_hash

    def verify(self, source, restored, source_bucket, restored_bucket, empty_bucket):
        self.provision_owner(source, source_bucket)
        data = (ROOT / "data/sample_btc_1h.csv").read_bytes()
        hashes = {}
        build = digest(self.cli.read_bytes())
        with self.stack("original", source, source_bucket) as base:
            dataset = json.loads(self.api(base, "/v1/datasets?symbol=BTC&quote_currency=EUR", data, "text/csv", 201))
            assert dataset["id"] == digest(data)
            full = {"dataset": dataset["id"], "options": {"strategy": "all", "capital": 1800}}
            walk = {"dataset": dataset["id"], "options": {"strategy": "MomentumSMA", "capital": 1800},
                    "windows": {"train_months": 1, "test_months": 1, "step_months": 1}}
            for payload, expected in ((full, FULL), (walk, WALK)):
                created = json.loads(self.api(base, "/v1/runs", json.dumps(payload).encode(), status=202))
                result = self.complete(base, created["id"])
                assert result["build"] == build
                original = self.artifact_hashes(base, result)
                assert set(original) == expected
                hashes[created["id"]] = (original, result["resolved_spec"])
        # Stop writers before capturing the two halves of the fixture backup.
        pair_start = time.monotonic()
        evidence = self.database_restore(source, restored)
        object_start = time.monotonic()
        copied, object_bytes = self.copy_and_verify_objects(source_bucket, restored_bucket, dataset["id"])
        evidence["object_copy_verify_s"] = time.monotonic() - object_start
        evidence["migration_lock_probe"] = self.migration_lock_probe(restored)
        with self.stack("restored", restored, restored_bucket) as base:
            assert json.loads(self.api(base, "/v1/datasets/" + dataset["id"])) == dataset
            for run_id, (expected, spec) in hashes.items():
                result = self.complete(base, run_id)
                assert self.artifact_hashes(base, result) == expected and result["resolved_spec"] == spec
                link = json.loads(self.api(base, result["artifacts"]["summary.json"], link="true"))["url"]
                assert urlsplit(link).netloc == urlsplit(self.endpoint).netloc
                assert digest(request(link)) == expected["summary.json"]
                new_id = json.loads(self.api(base, f"/v1/runs/{run_id}/repeat", b"", status=202))["id"]
                replay = self.complete(base, new_id)
                actual = self.artifact_hashes(base, replay)
                assert replay["resolved_spec"] == spec and actual.keys() == expected.keys()
                assert all(actual[name] == value for name, value in expected.items() if name != "manifest.json")
                assert replay["build"] == build
            run_id, (expected, _) = next(iter(hashes.items()))
            self.tenant_canary(base, run_id)
            evidence["paired_recovery_canary_s"] = time.monotonic() - pair_start
            self.wrong_generation_probe(base, restored, restored_bucket, run_id, expected["summary.json"])
        with self.stack("without-objects", restored, empty_bucket, worker=False) as base:
            for run_id in hashes:
                result = self.complete(base, run_id)
                self.api(base, result["artifacts"]["summary.json"], status=503)
        return {
            "schema_version": 1,
            "scope": "disposable_loopback_fixture",
            "workload": {"dataset_bytes": len(data), "runs": len(hashes), "object_count": copied,
                         "object_bytes": object_bytes,
                         "restored_artifact_counts": [len(x[0]) for x in hashes.values()]},
            "checks": {"cli_sha256": build, "dataset_sha256": digest(data), "tenant_isolation": True,
                       "exact_repeat": True, "signed_download_checksum": True, "database_only_status": 503,
                       "missing_generation_status": 503, "wrong_generation_checksum_status": 503},
            "measurements": evidence,
        }

    def clean_bucket(self, bucket):
        for page in self.client.get_paginator("list_objects_v2").paginate(Bucket=bucket):
            if objects := [{"Key": obj["Key"]} for obj in page.get("Contents", [])]:
                result = self.client.delete_objects(Bucket=bucket, Delete={"Objects": objects})
                if result.get("Errors"):
                    raise RuntimeError("Object store rejected part of the cleanup")
        self.client.delete_bucket(Bucket=bucket)


def cleanup(fixture, buckets, databases):
    failures = []

    def remove(kind, resource, action, *args):
        try:
            action(*args)
        except Exception as error:
            # Backend exceptions can expose connection details. Report generated names only.
            failures.append(f"{kind} {resource} ({type(error).__name__})")

    for bucket in reversed(buckets):
        remove("bucket", bucket, fixture.clean_bucket, bucket)
    for db in reversed(databases):
        remove("database", db, fixture.sql, "DROP DATABASE {} WITH (FORCE)", db)
    return failures


def main(argv=()):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--evidence", type=Path, help="Write local JSON evidence after checks and cleanup pass")
    args = parser.parse_args(argv)
    admin = os.environ["QBT_TEST_RESTORE_ADMIN_DSN"]
    endpoint = os.environ["QBT_TEST_RESTORE_S3_ENDPOINT"]
    nonce = uuid4().hex[:12]
    dbs = [f"qbt_restore_{stage}_{nonce}" for stage in ("source", "restored")]
    buckets = [f"qbt-restore-{stage}-{nonce}" for stage in ("source", "restored", "empty")]
    with TemporaryDirectory(prefix="qbt-paired-restore-") as tmp:
        fixture = Fixture(Path(tmp), admin, endpoint)
        created_dbs, created_buckets = [], []
        try:
            for db in dbs:
                fixture.sql("CREATE DATABASE {}", db)
                created_dbs.append(db)
            for bucket in buckets:
                fixture.client.create_bucket(Bucket=bucket)
                created_buckets.append(bucket)
            evidence = fixture.verify(*dbs, *buckets)
        except Exception:
            for log in fixture.logs:
                print(f"--- {log.name} ---", file=sys.stderr)
                try:
                    print("\n".join(log.read_text(errors="replace").splitlines()[-25:]), file=sys.stderr)
                except OSError as error:
                    print(f"Could not read log: {error.strerror}", file=sys.stderr)
            raise
        finally:
            original = sys.exception()
            failures = cleanup(fixture, created_buckets, created_dbs)
            if failures:
                message = "Disposable fixture cleanup failed: " + "; ".join(failures)
                print(message, file=sys.stderr)
                if original is None:
                    raise RuntimeError(message)
                original.add_note(message)

    evidence["cleanup"] = {"status": "complete", "buckets": len(created_buckets), "databases": len(created_dbs)}
    if args.evidence:
        with args.evidence.open("x", encoding="utf-8") as file:
            json.dump(evidence, file, indent=2, sort_keys=True)
            file.write("\n")
    print("Paired restore checks passed and disposable resources were removed.")


if __name__ == "__main__":
    main(sys.argv[1:])
