"""Exercise the paired PostgreSQL/RustFS backup contract on disposable services."""

import base64
import hashlib
import json
import os
import shlex
import socket
import subprocess
import sys
import time
from contextlib import contextmanager, suppress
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
        if conn.get("host") not in {"localhost", "127.0.0.1", "::1"} or urlsplit(endpoint).hostname not in {
            "localhost", "127.0.0.1", "::1",
        }:
            raise ValueError("Restore fixture requires disposable loopback PostgreSQL and S3 endpoints")
        self.path, self.admin, self.endpoint = path, admin, endpoint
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
        token = base64.b64encode(f"{owner['account_id']}:{owner['token']}".encode()).decode()
        self.http_headers = {"Authorization": f"Basic {token}", "X-QBT-Request": "1"}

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

    def api(self, base, path, data=None, content_type="application/json", status=200, **query):
        uri = urlsplit(path)
        assert not uri.scheme and not uri.netloc and uri.path.startswith("/v1/")
        args = parse_qs(uri.query)
        args.setdefault("project", [LOCAL_PROJECT])
        args.update(query)
        target = urlunsplit(("", "", uri.path, urlencode(args, doseq=True), ""))
        return request(base + target, data, {**self.http_headers, "Content-Type": content_type}, status)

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
            subprocess.run(command("pg_dump", source, "--format=custom"), stdout=backup, env=env, check=True)
            backup.seek(0)
            subprocess.run(command("pg_restore", target, "--no-owner", "--no-privileges", "--single-transaction"),
                           stdin=backup, env=env, check=True)

    def copy_and_verify_objects(self, source, target, dataset_hash):
        keys = [entry["Key"] for page in self.client.get_paginator("list_objects_v2").paginate(Bucket=source)
                for entry in page.get("Contents", [])]
        assert keys
        dataset_matched = False
        for key in keys:
            original = self.client.get_object(Bucket=source, Key=key)
            raw = original["Body"].read()
            if f"/datasets/{LOCAL_PROJECT}/{dataset_hash}/" in key:
                assert digest(raw) == dataset_hash
                dataset_matched = True
            self.client.copy_object(Bucket=target, Key=key, CopySource={"Bucket": source, "Key": key})
            recovered = self.client.get_object(Bucket=target, Key=key)
            assert digest(recovered["Body"].read()) == digest(raw), key
        assert dataset_matched, "The backed-up dataset object was not found"
        return len(keys)

    def verify(self, source, restored, source_bucket, restored_bucket, empty_bucket):
        self.provision_owner(source, source_bucket)
        data = (ROOT / "data/sample_btc_1h.csv").read_bytes()
        hashes = {}
        with self.stack("original", source, source_bucket) as base:
            dataset = json.loads(self.api(base, "/v1/datasets?symbol=BTC&quote_currency=EUR", data, "text/csv", 201))
            assert dataset["id"] == digest(data)
            full = {"dataset": dataset["id"], "options": {"strategy": "all", "capital": 1800}}
            walk = {"dataset": dataset["id"], "options": {"strategy": "MomentumSMA", "capital": 1800},
                    "windows": {"train_months": 1, "test_months": 1, "step_months": 1}}
            for payload, expected in ((full, FULL), (walk, WALK)):
                created = json.loads(self.api(base, "/v1/runs", json.dumps(payload).encode(), status=202))
                result = self.complete(base, created["id"])
                assert result["build"] == digest(self.cli.read_bytes())
                original = self.artifact_hashes(base, result)
                assert set(original) == expected
                hashes[created["id"]] = (original, result["resolved_spec"])
        # Stop writers before capturing the two halves of the fixture backup.
        self.database_restore(source, restored)
        copied = self.copy_and_verify_objects(source_bucket, restored_bucket, dataset["id"])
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
        with self.stack("without-objects", restored, empty_bucket, worker=False) as base:
            for run_id in hashes:
                result = self.complete(base, run_id)
                self.api(base, result["artifacts"]["summary.json"], status=503)
        print(f"Paired restore verified {copied} S3 objects, 5+3 artifact hashes, signed downloads, and exact repeats.")

    def clean_bucket(self, bucket):
        for page in self.client.get_paginator("list_objects_v2").paginate(Bucket=bucket):
            if objects := [{"Key": obj["Key"]} for obj in page.get("Contents", [])]:
                self.client.delete_objects(Bucket=bucket, Delete={"Objects": objects})
        self.client.delete_bucket(Bucket=bucket)


def main():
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
            fixture.verify(*dbs, *buckets)
        except Exception:
            for log in fixture.logs:
                print(f"--- {log.name} ---", file=sys.stderr)
                try:
                    print("\n".join(log.read_text(errors="replace").splitlines()[-25:]), file=sys.stderr)
                except OSError as error:
                    print(f"Could not read log: {error.strerror}", file=sys.stderr)
            raise
        finally:
            for bucket in reversed(created_buckets):
                with suppress(Exception):
                    fixture.clean_bucket(bucket)
            for db in reversed(created_dbs):
                with suppress(Exception):
                    fixture.sql("DROP DATABASE {} WITH (FORCE)", db)


if __name__ == "__main__":
    main()
