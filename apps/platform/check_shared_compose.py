"""Exercise shared-mode Compose end to end against a real Docker daemon.

Run from the repository root with the API image already built and tagged
`${COMPOSE_PROJECT_NAME}-platform:local`. Use a disposable Compose project name:
the check provisions cluster-wide roles in that project's PostgreSQL volume and
leaves teardown (`docker compose down --volumes`) to the caller.

It follows apps/platform/README.md "Provision database roles for shared
Compose": provision roles as the bootstrap administrator, migrate once as
qbt_migrator, create the Local owner as qbt_maintenance, then start API and
worker through compose.shared.yaml with only their own role DSNs.
"""

import base64
import hashlib
import json
import os
import secrets
import subprocess
import time
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

ROLES = ("qbt_migrator", "qbt_api", "qbt_worker", "qbt_maintenance")
LOCAL_PROJECT = "00000000-0000-0000-0000-000000000001"
EXPECTED_ARTIFACTS = {"report.html", "orders.csv", "summary.json", "equity.json", "manifest.json"}
PORT = os.environ.get("QBT_PORT", "8766")
BASE = f"http://127.0.0.1:{PORT}"
BASE_COMPOSE = ("docker", "compose")
SHARED_COMPOSE = ("docker", "compose", "-f", "compose.yaml", "-f", "compose.shared.yaml")
# Keep DSNs out of argv: `-e NAME` forwards the value from this process's environment.
SECRET_ENV = ("DATABASE_URL", "QBT_API_DATABASE_URL", "QBT_WORKER_DATABASE_URL", "PGPASSWORD")


def run(*args, env=None, data=None, check=True):
    environment = {k: v for k, v in os.environ.items() if k not in SECRET_ENV}
    environment.update(env or {})
    result = subprocess.run(args, input=data, env=environment, capture_output=True, timeout=300)
    if check and result.returncode:
        raise RuntimeError(f"{args[:4]} failed ({result.returncode}):\n{result.stderr.decode(errors='replace')}")
    return result


def admin_sql(statement, *variables):
    args = ["psql", "-XAt", "-v", "ON_ERROR_STOP=1", "-U", "qbt", "-d", "qbt"]
    for name, value in variables:
        args += ["-v", f"{name}={value}"]
    return run(*BASE_COMPOSE, "exec", "-T", "postgres", *args, data=statement.encode()).stdout.decode()


def denied_as(role, password, statement):
    result = run(*BASE_COMPOSE, "exec", "-T", "-e", "PGPASSWORD", "postgres",
                 "psql", "-XAt", "-v", "ON_ERROR_STOP=1", "-h", "127.0.0.1", "-U", role, "-d", "qbt",
                 "-c", statement, env={"PGPASSWORD": password}, check=False)
    stderr = result.stderr.decode(errors="replace")
    assert result.returncode != 0 and "permission denied" in stderr, (role, statement, stderr)


def one_off(dsn, *command, env=None):
    """Run an operator command in a throwaway API container under one role."""
    extra = []
    for name in (env or {}):
        extra += ["-e", name]
    return run(*BASE_COMPOSE, "run", "--rm", "--no-deps", "-T", "--pull", "never",
               "-e", "DATABASE_URL", *extra, "api", *command,
               env={"DATABASE_URL": dsn, **(env or {})}, check=False)


def http(path, *, auth=None, data=None, content_type="application/json"):
    headers = {"X-QBT-Request": "1", "Content-Type": content_type}
    if auth:
        headers["Authorization"] = "Basic " + base64.b64encode(f"{auth[0]}:{auth[1]}".encode()).decode()
    try:
        with urlopen(Request(BASE + path, data=data, headers=headers), timeout=15) as response:
            return response.status, response.read()
    except HTTPError as error:
        return error.code, error.read()


def main():
    # The override refuses to render without the per-service DSNs (no fallback to the admin DSN).
    missing = run(*SHARED_COMPOSE, "config", "--quiet", check=False)
    assert missing.returncode != 0 and b"qbt_api connection string" in missing.stderr, missing.stderr

    run(*BASE_COMPOSE, "up", "-d", "--wait", "--wait-timeout", "90", "postgres")
    sql = Path("apps/platform/provision_shared_roles.sql").read_text()
    admin_sql(sql)
    passwords = {role: secrets.token_hex(24) for role in ROLES}
    admin_sql("".join(f"ALTER ROLE {role} PASSWORD :'{role}';\n" for role in ROLES), *passwords.items())
    dsn = {role: f"postgresql://{role}:{password}@postgres/qbt" for role, password in passwords.items()}
    admin_dsn = f"postgresql://qbt:{os.environ.get('QBT_DB_PASSWORD', 'qbt-local')}@postgres/qbt"

    verify = {"QBT_DB_SCHEMA_MODE": "verify"}
    probe = ("python", "-c", "import sys; sys.path.insert(0, 'apps/platform'); "
             "from shared import initialize_runtime; initialize_runtime(sys.argv[1])")
    # Before migration the API role must refuse to start rather than create the schema.
    result = one_off(dsn["qbt_api"], *probe, "qbt_api", env=verify)
    assert result.returncode and b"schema is missing" in result.stderr, result.stderr

    migrated = one_off(dsn["qbt_migrator"], "python", "apps/platform/migrate_shared_db.py")
    assert migrated.returncode == 0, migrated.stderr
    versions = admin_sql("SELECT count(*) FROM qbt_schema_migrations").strip()
    owners = admin_sql("SELECT DISTINCT tableowner FROM pg_tables WHERE tablename LIKE 'qbt\\_%'").split()
    assert owners == ["qbt_migrator"], owners

    # Runtime services refuse the bootstrap superuser and each other's roles.
    for wrong in (admin_dsn, dsn["qbt_worker"]):
        result = one_off(wrong, *probe, "qbt_api", env=verify)
        assert result.returncode and b"Expected PostgreSQL role qbt_api" in result.stderr, result.stderr
    result = one_off(dsn["qbt_api"], *probe, "qbt_worker", env=verify)
    assert result.returncode and b"Expected PostgreSQL role qbt_worker" in result.stderr, result.stderr

    created = one_off(dsn["qbt_maintenance"], "python", "apps/platform/manage_projects.py", "create-account",
                      env=verify)
    assert created.returncode == 0, created.stderr
    owner = json.loads(created.stdout)
    owner = (owner["account_id"], owner["token"])
    bootstrapped = one_off(dsn["qbt_maintenance"], "python", "apps/platform/manage_projects.py",
                           "bootstrap-owner", owner[0], env=verify)
    assert bootstrapped.returncode == 0, bootstrapped.stderr

    service_env = {"QBT_API_DATABASE_URL": dsn["qbt_api"], "QBT_WORKER_DATABASE_URL": dsn["qbt_worker"],
                   "QBT_PORT": PORT}
    run(*SHARED_COMPOSE, "up", "-d", "--no-build", "--wait", "--wait-timeout", "90", env=service_env)

    ids = {s: run(*BASE_COMPOSE, "ps", "-q", s).stdout.decode().strip() for s in ("api", "worker")}
    expected_roles = {"api": "qbt_api", "worker": "qbt_worker"}
    for service, container in ids.items():
        env = dict(line.split("=", 1) for line in json.loads(
            run("docker", "inspect", "--format", "{{json .Config.Env}}", container).stdout))
        assert env["DATABASE_URL"].startswith(f"postgresql://{expected_roles[service]}:"), service
        assert env["QBT_DB_SCHEMA_MODE"] == "verify", service
        leaked = [k for k, v in env.items() if passwords["qbt_migrator"] in v or admin_dsn in v
                  or passwords["qbt_maintenance"] in v]
        assert not leaked, (service, leaked)
    assert dict(line.split("=", 1) for line in json.loads(run(
        "docker", "inspect", "--format", "{{json .Config.Env}}", ids["api"]).stdout))["QBT_SHARED_ACCESS"] == "1"

    status, _ = http("/v1/projects")
    assert status == 401, status
    status, _ = http("/v1/projects", auth=(owner[0], "wrong-token"))
    assert status == 401, status
    status, body = http("/v1/projects", auth=owner)
    assert status == 200, body
    projects = json.loads(body)["projects"]
    assert [(p["id"], p["role"]) for p in projects] == [(LOCAL_PROJECT, "owner")], projects

    project = f"project={LOCAL_PROJECT}"
    source = Path("apps/platform/fixtures/hourly.csv").read_bytes()
    status, body = http(f"/v1/datasets?{project}", auth=owner, data=source, content_type="text/csv")
    assert status == 201, body
    dataset = json.loads(body)["id"]
    options = json.dumps({"dataset": dataset, "options": {"strategy": "DCA", "capital": 1000}}).encode()
    status, body = http(f"/v1/runs?{project}", auth=owner, data=options)
    assert status == 202, body
    run_id = json.loads(body)["id"]
    for _ in range(240):
        status, body = http(f"/v1/runs/{run_id}?{project}", auth=owner)
        assert status == 200, body
        result = json.loads(body)
        if result["state"] in {"succeeded", "failed", "cancelled"}:
            break
        time.sleep(0.5)
    assert result["state"] == "succeeded", result
    cli_hash = run(*BASE_COMPOSE, "exec", "-T", "worker", "sha256sum", "/usr/local/bin/qbt").stdout.split()[0]
    assert result["build"] == cli_hash.decode(), (result["build"], cli_hash)
    assert result["artifacts"].keys() == EXPECTED_ARTIFACTS, result["artifacts"]
    hashes = {}
    for name, path in result["artifacts"].items():
        status, content = http(path, auth=owner)
        assert status == 200 and content, (name, status)
        hashes[name] = hashlib.sha256(content).hexdigest()
    status, _ = http(result["artifacts"]["summary.json"])
    assert status == 401, status

    # Only the two runtime roles talk to the database while the stack is up.
    users = admin_sql("SELECT DISTINCT usename FROM pg_stat_activity WHERE datname = 'qbt' "
                      "AND backend_type = 'client backend' AND pid <> pg_backend_pid()").split()
    assert set(users) <= {"qbt_api", "qbt_worker"} and users, users

    for role in ("qbt_api", "qbt_worker"):
        denied_as(role, passwords[role], "CREATE TABLE public.permission_probe (id integer)")
        denied_as(role, passwords[role], "UPDATE qbt_schema_migrations SET name = name")
    denied_as("qbt_api", passwords["qbt_api"], "DELETE FROM qbt_runs")
    denied_as("qbt_worker", passwords["qbt_worker"], "SELECT token_digest FROM qbt_accounts")

    print(f"Shared Compose verified: {versions} migrations owned by qbt_migrator, run {run_id} "
          f"completed as qbt_api/qbt_worker with {len(hashes)} artifacts.")


if __name__ == "__main__":
    main()
