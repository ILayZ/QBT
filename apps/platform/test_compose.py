"""Smoke-test a running Compose project and restore its backup to a new database."""

import hashlib
import json
import os
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.request import Request, urlopen
from uuid import UUID, uuid4

BASE = f"http://127.0.0.1:{os.environ.get('QBT_PORT', '8765')}"
LOCAL_PROJECT = "00000000-0000-0000-0000-000000000001"
EXPECTED_ARTIFACTS = {"report.html", "orders.csv", "summary.json", "equity.json", "manifest.json"}


def request(path, data=None, content_type="application/json"):
    request = Request(BASE + path, data=data, headers={"Content-Type": content_type, "X-QBT-Request": "1"})
    with urlopen(request, timeout=10) as response:
        return response.read()


def docker(*args, data=None):
    return subprocess.run(["docker", *args], input=data, stdout=subprocess.PIPE, check=True).stdout


def postgres(*args, data=None):
    return docker("compose", "exec", "-T", "postgres", *args, data=data)


def database_result(db, run_id):
    return json.loads(postgres(
        "psql", "-XAt", "-v", "ON_ERROR_STOP=1", "-U", "qbt", "-d", db, "-c",
        f"""
        SELECT json_build_object(
            'dataset', d.id,
            'project', r.project_id,
            'format', d.format,
            'symbol', d.symbol,
            'quote_currency', d.quote_currency,
            'validation', d.validation,
            'source', d.source,
            'input_sha256', encode(sha256(d.csv), 'hex'),
            'state', r.state,
            'options', r.options,
            'build', r.build,
            'resolved_spec', r.resolved_spec,
            'artifacts', (
                SELECT json_object_agg(name, encode(sha256(content), 'hex'))
                FROM qbt_artifacts WHERE run_id = r.id
            )
        )
        FROM qbt_runs r JOIN qbt_datasets d ON (d.project_id, d.id) = (r.project_id, r.dataset)
        WHERE r.id = '{run_id}'
        """,
    ))


@contextmanager
def temporary_database():
    name = f"qbt_restore_{uuid4().hex}"
    postgres("createdb", "-U", "qbt", "--template=template0", name)
    try:
        yield name
    finally:
        postgres("dropdb", "-U", "qbt", name)


def restore_backup(source, destination):
    backup = postgres("pg_dump", "-U", "qbt", "-d", source, "--format=custom")
    postgres("pg_restore", "-U", "qbt", "-d", destination, "--no-owner", "--no-privileges",
             "--single-transaction", data=backup)


def verify_historical_upgrade():
    source = Path("apps/platform/fixtures/hourly.csv").read_bytes()
    dataset = hashlib.sha256(source).hexdigest()
    run_id = uuid4()
    artifacts = {"report.html": b"<html>Archived run</html>", "orders.csv": b"strategy,side\nDCA,buy\n",
                 "manifest.json": b'{"version":1}\n'}
    with temporary_database() as archive, temporary_database() as restored:
        sql = Path("apps/platform/fixtures/pre_catalog.sql").read_text()
        sql += f"""
            INSERT INTO qbt_datasets VALUES ('{dataset}', decode('{source.hex()}', 'hex'));
            INSERT INTO qbt_runs (id, dataset, options, build, state) VALUES
                ('{run_id}', '{dataset}', '{{"strategy":"DCA"}}', 'archived-build', 'succeeded');
        """
        for name, content in artifacts.items():
            sql += f"INSERT INTO qbt_artifacts VALUES ('{run_id}', '{name}', decode('{content.hex()}', 'hex'));\n"
        postgres("psql", "-X", "-v", "ON_ERROR_STOP=1", "-U", "qbt", "-d", archive, data=sql.encode())
        restore_backup(archive, restored)
        docker("compose", "exec", "-T", "api", "python", "-c", """
import os, sys
from urllib.parse import urlsplit, urlunsplit
url = urlsplit(os.environ["DATABASE_URL"])
os.environ["DATABASE_URL"] = urlunsplit(url._replace(path="/" + sys.argv[1]))
sys.path.insert(0, "apps/platform")
from shared import initialize
initialize()
initialize()
""", restored)
        expected = {"dataset": dataset, "project": LOCAL_PROJECT, "format": "csv", "symbol": None,
                    "quote_currency": None, "validation": None, "source": None, "input_sha256": dataset,
                    "state": "succeeded",
                    "build": "archived-build", "options": {"strategy": "DCA"}, "resolved_spec": None,
                    "artifacts": {name: hashlib.sha256(content).hexdigest() for name, content in artifacts.items()}}
        assert database_result(restored, run_id) == expected


def submit_run(dataset, options, **settings):
    payload = json.dumps({"dataset": dataset, "options": options, **settings}).encode()
    job = json.loads(request("/v1/runs", payload))
    run_id = UUID(job["id"])
    assert job["state"] == "queued", job
    for _ in range(120):
        status = json.loads(request(f"/v1/runs/{run_id}"))
        if status["state"] in ("succeeded", "failed"):
            break
        time.sleep(0.5)
    assert status["state"] == "succeeded", status
    return run_id, status


def main():
    assert json.loads(request("/healthz")) == {"status": "ok"}
    ids = [docker("compose", "ps", "-q", service).decode().strip() for service in ("api", "worker")]
    images = [docker("inspect", "--format", "{{.Image}}", cid) for cid in ids]
    assert images[0] == images[1], images
    cli_hash = docker("compose", "exec", "-T", "worker", "sha256sum", "/usr/local/bin/qbt").decode().split()[0]
    port_bindings = json.loads(docker("inspect", "--format", "{{json .HostConfig.PortBindings}}", ids[0]))
    assert port_bindings == {"8765/tcp": [{"HostIp": "127.0.0.1", "HostPort": BASE.rsplit(":", 1)[1]}]}, port_bindings

    source = Path("data/sample_btc_1h.csv").read_bytes()
    metadata = json.loads(request("/v1/datasets?symbol=BTC&quote_currency=USD", source, "text/csv"))
    dataset = metadata["id"]
    assert dataset == hashlib.sha256(source).hexdigest()
    assert metadata["row_count"] == 4320 and metadata["schema_version"] == 1
    assert metadata["source"] is None
    assert json.loads(request(f"/v1/datasets/{dataset}")) == metadata
    run_id, status = submit_run(dataset, {"strategy": "all", "capital": 1800})
    assert status["build"] == cli_hash
    assert status["artifacts"].keys() == EXPECTED_ARTIFACTS, status
    artifacts = {name: request(path) for name, path in status["artifacts"].items()}
    assert b"<svg" in artifacts["report.html"]
    assert b"strategy" in artifacts["orders.csv"].splitlines()[0]
    for name in ("summary.json", "equity.json"):
        assert json.loads(artifacts[name])["version"] == 1
    assert json.loads(artifacts["manifest.json"])["spec"]["include_benchmarks"]

    assert json.loads(artifacts["summary.json"])["quote_currency"] == "USD"
    expected = {
        "dataset": dataset,
        "project": LOCAL_PROJECT,
        "format": "csv",
        "symbol": "BTC",
        "quote_currency": "USD",
        "validation": {key: metadata[key] for key in ("schema_version", "timeframe", "row_count", "start", "end")},
        "source": None,
        "input_sha256": dataset,
        "state": "succeeded",
        "build": cli_hash,
        "artifacts": {name: hashlib.sha256(data).hexdigest() for name, data in artifacts.items()},
    }
    window_id, window = submit_run(dataset, {"strategy": "MomentumSMA"},
                                   windows={"train_months": 1, "test_months": 2, "step_months": 1})
    assert window["build"] == cli_hash
    assert window["artifacts"].keys() == {"manifest.json", "summary.json", "report.html"}
    window_hashes = {name: hashlib.sha256(request(path)).hexdigest() for name, path in window["artifacts"].items()}
    records = {}
    for record_id, result, hashes in ((run_id, status, expected["artifacts"]), (window_id, window, window_hashes)):
        snapshot = database_result("qbt", record_id)
        resolved = dict(snapshot["resolved_spec"])
        resolved["manifest"] = json.loads(resolved["manifest"])
        assert resolved == result["resolved_spec"]
        assert snapshot == {**expected, "artifacts": hashes, "options": result["options"],
                            "resolved_spec": snapshot["resolved_spec"]}
        records[record_id] = snapshot
    with temporary_database() as restored:
        restore_backup("qbt", restored)
        for db in ("qbt", restored):
            for record_id, snapshot in records.items():
                assert database_result(db, record_id) == snapshot, (db, record_id)
    verify_historical_upgrade()
    print(f"Verified restored dataset and artifacts for portfolio {run_id}, windows {window_id}, "
          "and a pre-catalog archive.")


def test_platform_compose():
    main()


if __name__ == "__main__":
    main()
