"""Run authorization and populated upgrade checks on an isolated PostgreSQL database."""

import argparse
import base64
import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo
from psycopg.errors import ForeignKeyViolation
from psycopg.types.json import Jsonb

from shared import BINARY, LOCAL_PROJECT_ID, connect
from shared import STANDARD_ARTIFACTS as ARTIFACTS

pytestmark = [pytest.mark.db, pytest.mark.browser]

PLATFORM = Path(__file__).resolve().parent
WINDOWS = {"train_months": 1, "test_months": 2, "step_months": 1}


@contextmanager
def isolated_database():
    dsn = os.environ["DATABASE_URL"]
    name = "qbt_project_test_" + uuid4().hex
    with psycopg.connect(dsn, autocommit=True) as control:
        control.execute(sql.SQL("CREATE DATABASE {} TEMPLATE template0").format(sql.Identifier(name)))
        try:
            with patch.dict(os.environ, {"DATABASE_URL": make_conninfo(dsn, dbname=name)}):
                yield
        finally:
            control.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))


def seed_legacy():
    # api runs the CLI on import; deferring it keeps collection free of a built binary.
    from api import BUILD, Options, app, freeze_run
    from datasets import inspect_dataset

    source = Path("data/sample_btc_1h.csv").resolve()
    content = source.read_bytes()
    dataset_id = hashlib.sha256(content).hexdigest()
    metadata = {"id": dataset_id, "format": "csv", "symbol": "BTC", "quote_currency": "USD",
                "validation": inspect_dataset(content, "csv")}
    run_id, key = uuid4(), uuid4().hex
    explicit_options = {"strategy": "MomentumSMA", "windows": WINDOWS}
    options = {**Options(strategy="MomentumSMA").model_dump(), "windows": WINDOWS}
    app.state.build = BUILD
    snapshot = freeze_run({**metadata, "csv": content}, options)
    with tempfile.TemporaryDirectory() as directory:
        tmp = Path(directory)
        manifest = tmp / "manifest.json"
        manifest.write_text(snapshot.obj["manifest"])
        subprocess.run([str(BINARY), "replay", "--manifest", str(manifest), "--input", str(source),
                        "--output", str(tmp / "report.html"), "--summary", str(tmp / "summary.json")],
                       check=True, stdout=subprocess.DEVNULL)
        artifacts = {name: (tmp / name).read_bytes() for name in ("report.html", "summary.json", "manifest.json")}
    with connect() as db:
        db.execute((PLATFORM / "fixtures" / "pre_project.sql").read_text())
        db.execute("""
            INSERT INTO qbt_datasets (id, csv, symbol, quote_currency, validation)
            VALUES (%s, %s, 'BTC', 'USD', %s)
        """, (dataset_id, content, Jsonb(metadata["validation"])))
        db.execute("""
            INSERT INTO qbt_runs (id, dataset, options, state, build, resolved_spec, request_options,
                                  idempotency_scope, idempotency_key)
            VALUES (%s, %s, %s, 'succeeded', %s, %s, %s, 'local', %s)
        """, (run_id, dataset_id, Jsonb(options), BUILD, snapshot, Jsonb(explicit_options), key))
        for name, artifact in artifacts.items():
            db.execute("INSERT INTO qbt_artifacts VALUES (%s, %s, %s)", (run_id, name, artifact))
    return run_id, {"dataset": dataset_id, "options": {"strategy": "MomentumSMA"}, "windows": WINDOWS}, key, artifacts


def manage(*args):
    return json.loads(subprocess.check_output([sys.executable, str(PLATFORM / "manage_projects.py"), *map(str, args)]))


def api_command(port):
    return [sys.executable, "-m", "uvicorn", "api:app", "--app-dir", str(PLATFORM), "--port", str(port)]


def reject_startup(shared, diagnostic):
    result = subprocess.run(api_command(0), env={**os.environ, "QBT_SHARED_ACCESS": str(int(shared))},
                            capture_output=True, text=True, timeout=15)
    assert result.returncode == 3 and diagnostic in result.stderr, result.stderr


@contextmanager
def running_services(shared, *, worker=False):
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        port = server.getsockname()[1]
    base = f"http://127.0.0.1:{port}"
    env = {**os.environ, "QBT_SHARED_ACCESS": str(int(shared))}
    with tempfile.TemporaryFile() as logs:
        services = [subprocess.Popen(api_command(port), env=env, stdout=logs, stderr=logs)]
        if worker:
            services.append(subprocess.Popen([sys.executable, str(PLATFORM / "worker.py")], env=env,
                                             stdout=logs, stderr=logs))
        try:
            deadline = time.monotonic() + 15
            while True:
                try:
                    with urlopen(base + "/healthz", timeout=1) as response:
                        assert response.status == 200
                    break
                except OSError:
                    if services[0].poll() is not None or time.monotonic() >= deadline:
                        raise
                    time.sleep(0.1)
            yield base
        except Exception:
            logs.seek(0)
            print(logs.read().decode(errors="replace"), file=sys.stderr)
            raise
        finally:
            for service in services:
                service.terminate()
            for service in services:
                try:
                    service.wait(10)
                except subprocess.TimeoutExpired:
                    service.kill()
                    service.wait()


def call(base, path, *, account=None, project=None, method="GET", status=200, payload=None, raw=None,
         headers=None, write_guard=True, check_private=False):
    if project is not None:
        path += ("&" if "?" in path else "?") + urlencode({"project": project})
    request_headers = dict(headers or {})
    if account:
        credentials = f"{account['account_id']}:{account['token']}".encode()
        request_headers["Authorization"] = "Basic " + base64.b64encode(credentials).decode()
    if method not in {"GET", "OPTIONS"} and write_guard:
        request_headers["X-QBT-Request"] = "1"
    data = raw
    if payload is not None:
        request_headers["Content-Type"] = "application/json"
        data = json.dumps(payload).encode()
    try:
        response = urlopen(Request(base + path, method=method, data=data, headers=request_headers), timeout=15)
    except HTTPError as error:
        response = error
    with response:
        body = response.read()
        assert response.code == status, (method, path, response.code, status, body[:1000])
        if check_private:
            assert response.headers["Cache-Control"] == "private, no-store"
        if status == 401:
            assert response.headers["WWW-Authenticate"] == 'Basic realm="QBT"'
        if not body:
            return None
        if "/artifacts/" not in path and response.headers.get_content_type() == "application/json":
            return json.loads(body)
        return body


def finish_run(client, run_id, project):
    deadline = time.monotonic() + 45
    while True:
        run = client(f"/v1/runs/{run_id}", project=project)
        if run["state"] not in {"queued", "running"} or time.monotonic() >= deadline:
            break
        time.sleep(0.1)
    assert run["state"] == "succeeded", run
    return run


def preserve_legacy(client, legacy, project=None):
    run_id, request, key, artifacts = legacy
    migrated = client(f"/v1/runs/{run_id}", project=project)
    assert migrated["options"]["windows"] == WINDOWS
    assert migrated["resolved_spec"]["manifest"] == json.loads(artifacts["manifest.json"])
    for name, content in artifacts.items():
        assert client(migrated["artifacts"][name]) == content
    retry = client("/v1/runs", project=project, method="POST", status=202, payload=request,
                   headers={"Idempotency-Key": key})
    assert retry == {"id": str(run_id), "state": "succeeded"}


def shared_browser(base, account, project, foreign, run):
    from playwright.sync_api import expect, sync_playwright

    chrome = shutil.which("google-chrome") or shutil.which("chromium")
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=chrome)
        page = browser.new_page(http_credentials={"username": account["account_id"], "password": account["token"]})
        page.goto(f"{base}/?project={project}&run={run['id']}")
        edit = page.get_by_role("button", name="Edit a copy")
        expect(edit).to_be_enabled()
        edit.click()
        expect(page.get_by_label("Saved dataset")).to_have_value(run["dataset"])
        ledger = page.get_by_role("link", name="Download order ledger")
        with page.expect_download() as download:
            ledger.click()
        assert Path(download.value.path()).read_bytes()
        page.get_by_label("Initial capital").fill("1100")
        def is_run_submission(response):
            return response.request.method == "POST" and "/v1/runs?" in response.url

        with page.expect_response(is_run_submission) as submitted:
            page.get_by_role("button", name="Start backtest").click()
        assert submitted.value.status == 202
        copy = submitted.value.json()
        assert copy["id"] != run["id"]
        page.wait_for_url(f"{base}/?project={project}&run={copy['id']}")
        page.get_by_label("Project", exact=True).select_option(foreign)
        page.wait_for_url(f"{base}/?project={foreign}")
        expect(page.get_by_label("Project", exact=True)).to_have_value(foreign)
        assert "run=" not in page.url
        page.goto(f"{base}/?project={foreign}&run={run['id']}")
        expect(page.locator("#diagnostic")).to_have_text("Unknown run")
        expect(edit).to_be_hidden()
        browser.close()


def verify_shared(base, owner, other, second, legacy, *, browser):
    from api import BUILD

    local = str(LOCAL_PROJECT_ID)

    def as_owner(path, **kwargs):
        return call(base, path, account=owner, **kwargs)

    def as_other(path, **kwargs):
        return call(base, path, account=other, **kwargs)

    call(base, "/", status=401)
    call(base, "/v1/projects", status=401)
    call(base, "/v1/datasets", project=local, status=401, check_private=True,
         headers={"X-QBT-Account": owner["account_id"]})
    call(base, "/v1/datasets", project=local, status=401, account={**owner, "token": "x" * 43})
    as_owner("/v1/datasets", status=422)
    as_owner(f"/v1/datasets?project={local}", project=second, status=422)
    assert as_owner("/v1/projects")["projects"] == [{"id": local, "name": "Local", "role": "owner"}]
    assert as_other("/v1/projects")["projects"] == [{"id": second, "name": "Second", "role": "owner"}]
    as_owner("/v1/runs", project=second, status=404)
    as_other("/v1/datasets", project=local, status=404)
    preserve_legacy(as_owner, legacy, local)
    source_run, source_request, _, old_artifacts = legacy
    as_other("/v1/datasets/" + source_request["dataset"], project=second, status=404)
    as_other("/v1/runs", project=second, method="POST", status=404, payload=source_request)
    with connect() as db:
        try:
            db.execute("""
                INSERT INTO qbt_runs (id, project_id, dataset, build, options) VALUES (%s, %s, %s, %s, '{}'::jsonb)
            """, (uuid4(), second, source_request["dataset"], BUILD))
        except ForeignKeyViolation:
            db.rollback()
        else:
            raise AssertionError("Database permitted a foreign project dataset")
    exact = as_owner(f"/v1/runs/{source_run}/repeat", project=local, method="POST", status=202)
    replay = finish_run(as_owner, exact["id"], local)
    for name, content in old_artifacts.items():
        assert as_owner(replay["artifacts"][name]) == content

    hourly = (PLATFORM / "fixtures" / "hourly.csv").read_bytes()
    upload = {"method": "POST", "status": 201, "raw": hourly, "headers": {"Content-Type": "text/csv"}}
    first_dataset = as_owner("/v1/datasets?symbol=ONE", project=local, **upload)
    second_dataset = as_other("/v1/datasets?symbol=TWO", project=second, **upload)
    dataset_id = first_dataset["id"]
    assert dataset_id == second_dataset["id"]
    assert [row["symbol"] for row in as_other("/v1/datasets", project=second)["datasets"]] == ["TWO"]
    assert as_owner(f"/v1/datasets/{dataset_id}", project=local)["symbol"] == "ONE"
    payload = {"dataset": dataset_id, "options": {"strategy": "DCA", "capital": 1000}}
    submit = {"method": "POST", "status": 202, "payload": payload, "headers": {"Idempotency-Key": uuid4().hex}}
    first_run = as_owner("/v1/runs", project=local, **submit)
    second_run = as_other("/v1/runs", project=second, **submit)
    assert first_run["id"] != second_run["id"]
    for client, project, own, foreign, expected_symbol in (
        (as_owner, local, first_run, second_run, "ONE"), (as_other, second, second_run, first_run, "TWO"),
    ):
        assert client("/v1/runs", project=project, **submit)["id"] == own["id"]
        result = finish_run(client, own["id"], project)
        assert set(result["artifacts"]) == set(ARTIFACTS)
        assert json.loads(client(result["artifacts"]["summary.json"], check_private=True))["symbol"] == expected_symbol
        foreign_run = "/v1/runs/" + foreign["id"]
        client(foreign_run, project=project, status=404)
        client(foreign_run + "/repeat", project=project, method="POST", status=404)
        client("/v1/runs", project=project, method="POST", status=404,
               payload={**payload, "origin_run_id": foreign["id"]})
        client(foreign_run + "/cancel", project=project, method="POST", status=404)
        for name in ARTIFACTS:
            client(foreign_run + "/artifacts/" + name, project=project, status=404)
        client("/v1/runs?before=" + foreign["id"], project=project, status=404)
        page = client("/v1/runs?limit=1", project=project)
        assert own["id"] == page["runs"][0]["id"]
        if page["next"]:
            assert client("/v1/runs?before=" + page["next"], project=project)["runs"]
        assert foreign["id"] not in {r["id"] for r in client("/v1/runs", project=project)["runs"]}

    member_path = "/v1/project/members/" + other["account_id"]
    as_owner(member_path, project=local, method="PUT", status=403, write_guard=False)
    for _ in range(2):
        as_owner(member_path, project=local, method="PUT", status=204)
    members = as_owner("/v1/project/members", project=local)["members"]
    assert {row["account_id"]: row["role"] for row in members} == {
        owner["account_id"]: "owner", other["account_id"]: "member",
    }
    as_other(member_path, project=local, method="DELETE", status=403)
    as_other("/v1/project/members", project=local, status=403)
    as_owner("/v1/project/members/" + owner["account_id"], project=local, method="DELETE", status=409)
    assert as_other("/v1/runs", project=local, **submit)["id"] == first_run["id"]
    editable = as_other(f"/v1/runs/{first_run['id']}", project=local)
    repeated = as_other(f"/v1/runs/{editable['id']}/repeat", project=local, method="POST", status=202)
    assert repeated["id"] != editable["id"]
    if browser:
        shared_browser(base, other, local, second, editable)

    cancellable = uuid4()
    with connect() as db:
        db.execute("""
            INSERT INTO qbt_runs (id, project_id, dataset, build, options)
            VALUES (%s, %s, %s, 'unavailable', %s)
        """, (cancellable, local, dataset_id, Jsonb(payload["options"])))
    cancel_path = f"/v1/runs/{cancellable}/cancel"
    as_other(cancel_path, project=second, method="POST", status=404)
    as_other(cancel_path, project=local, method="POST", status=403, write_guard=False,
             headers={"Origin": "https://external.invalid"})
    assert as_other(cancel_path, project=local, method="POST")["state"] == "cancelled"
    as_owner(member_path, project=local, method="DELETE", status=204)
    as_other(f"/v1/runs/{editable['id']}", project=local, status=404)
    as_other(editable["artifacts"]["report.html"], status=404)
    rotated = manage("rotate-token", other["account_id"])
    as_other("/v1/projects", status=401)
    assert call(base, "/v1/projects", account=rotated)["projects"][0]["id"] == second


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--skip-browser", action="store_true", help="Run only the HTTP and PostgreSQL checks")
    args = parser.parse_args(argv)
    with isolated_database():
        legacy = seed_legacy()
        with running_services(shared=False) as base:
            def local_client(path, **kwargs):
                return call(base, path, **kwargs)
            preserve_legacy(local_client, legacy)
            assert local_client("/v1/projects")["shared"] is False
            local_client("/v1/datasets", project=uuid4(), status=404)
        reject_startup(shared=True, diagnostic="Bootstrap the Local project owner")
        owner, other = manage("create-account"), manage("create-account")
        second = manage("create-project", "Second", other["account_id"])["project_id"]
        assert manage("bootstrap-owner", owner["account_id"])["project_id"] == str(LOCAL_PROJECT_ID)
        reject_startup(shared=False, diagnostic="The Local project has an owner")
        with running_services(shared=True, worker=True) as base:
            call(base, "/metrics", status=404, check_private=True)
            call(base, "/metrics", account=owner, status=404, check_private=True)
            verify_shared(base, owner, other, second, legacy, browser=not args.skip_browser)
    print("Project isolation and populated PostgreSQL upgrade checks passed")


def test_platform_project_isolation():
    main([])


if __name__ == "__main__":
    main()
