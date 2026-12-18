"""Exercise the local-to-shared Compose upgrade end to end against a real Docker daemon.

Run from the repository root with the API image already built and tagged
`${COMPOSE_PROJECT_NAME}-platform:local`. COMPOSE_PROJECT_NAME must name a fresh,
disposable project: the check refuses the default `qbt` project and any project
that already has containers or volumes, before it starts anything or runs SQL.
It provisions cluster-wide roles in that project's PostgreSQL volume and leaves
teardown (`docker compose down --volumes`) to the caller.

It exercises both a migrated local volume and a fresh shared volume.
It follows apps/platform/README.md "Provision database roles for shared
Compose" from existing local-mode data: run a job in local mode, stop API and
worker, provision roles as the bootstrap administrator, migrate once as
qbt_migrator, bootstrap the Local owner as qbt_maintenance, then start API and
worker through compose.shared.yaml with only their own role DSNs.
"""

import base64
import hashlib
import json
import os
import re
import secrets
import subprocess
import time
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

ROLES = ("qbt_migrator", "qbt_api", "qbt_worker", "qbt_maintenance")
DEFAULT_PROJECT = "qbt"  # `name:` in compose.yaml
LOCAL_PROJECT = "00000000-0000-0000-0000-000000000001"
EXPECTED_ARTIFACTS = {"report.html", "orders.csv", "summary.json", "equity.json", "manifest.json"}
PORT = os.environ.get("QBT_PORT", "8766")
BASE = f"http://127.0.0.1:{PORT}"
BASE_COMPOSE = ("docker", "compose")
SHARED_COMPOSE = ("docker", "compose", "-f", "compose.yaml", "-f", "compose.shared.yaml")
# Keep DSNs out of argv: `-e NAME` forwards the value from this process's environment.
SECRET_ENV = (
    "DATABASE_URL", "QBT_API_DATABASE_URL", "QBT_WORKER_DATABASE_URL", "PGPASSWORD",
    "QBT_DB_PASSWORD", "QBT_SHARED_DB_INIT_PASSWORD", "QBT_SMOKE_BOOTSTRAP_PROBE",
)
FIXTURE_ADMIN = "qbt_smoke_admin"
BOOTSTRAP_REFUSAL = b"requires the bootstrap PostgreSQL role qbt to be NOLOGIN"
_secrets = []


def redact(text):
    for secret in _secrets:
        text = text.replace(secret, "[redacted]")
    return text


def run(*args, env=None, data=None, check=True):
    environment = {k: v for k, v in os.environ.items() if k not in SECRET_ENV}
    environment.update(env or {})
    try:
        result = subprocess.run(args, input=data, env=environment, capture_output=True, timeout=300)
    except subprocess.TimeoutExpired:
        # The default traceback would print the full argv and captured output.
        raise RuntimeError(f"{args[:4]} timed out") from None
    if check and result.returncode:
        stderr = redact(result.stderr.decode(errors="replace"))
        raise RuntimeError(f"{args[:4]} failed ({result.returncode}):\n{stderr}")
    return result


def require_fresh_project():
    """Refuse a default or reused project before any mutating Compose command or SQL."""
    project = os.environ.get("COMPOSE_PROJECT_NAME", "").strip()
    if not project or project == DEFAULT_PROJECT:
        raise SystemExit("Set COMPOSE_PROJECT_NAME to a fresh disposable project (not the default `qbt`)")
    label = f"label=com.docker.compose.project={project}"
    containers = run("docker", "ps", "-aq", "--filter", label).stdout.split()
    volumes = run("docker", "volume", "ls", "-q", "--filter", label).stdout.split()
    if containers or volumes:
        raise SystemExit(f"Compose project {project!r} already has containers or volumes; use a fresh name")
    return project


def admin_sql(script, *, role="qbt"):
    """Run SQL as the bootstrap administrator; secrets travel only on stdin."""
    completed = run(*BASE_COMPOSE, "exec", "-T", "postgres",
                    "psql", "-XAt", "-v", "ON_ERROR_STOP=1", "-U", role, "-d", "qbt", data=script.encode())
    return completed.stdout.decode()


def denied_as(role, password, statement):
    completed = run(*BASE_COMPOSE, "exec", "-T", "-e", "PGPASSWORD", "postgres",
                    "psql", "-XAt", "-v", "ON_ERROR_STOP=1", "-h", "127.0.0.1", "-U", role, "-d", "qbt",
                    "-c", statement, env={"PGPASSWORD": password}, check=False)
    stderr = redact(completed.stderr.decode(errors="replace"))
    assert completed.returncode != 0 and "permission denied" in stderr, (role, statement, stderr)


def one_off(dsn, *command, env=None):
    """Run an operator command in a throwaway API container under one role."""
    forwarded = []
    for name in (env or {}):
        forwarded += ["-e", name]
    return run(*BASE_COMPOSE, "run", "--rm", "--no-deps", "-T", "--pull", "never",
               "-e", "DATABASE_URL", *forwarded, "api", *command,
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


def container_env(container):
    raw = run("docker", "inspect", "--format", "{{json .Config.Env}}", container).stdout
    return dict(line.split("=", 1) for line in json.loads(raw))


def complete_run(query="", auth=None):
    """Upload the fixture, run DCA to completion and return (run_id, status, artifact hashes)."""
    source = Path("apps/platform/fixtures/hourly.csv").read_bytes()
    code, body = http(f"/v1/datasets{query}", auth=auth, data=source, content_type="text/csv")
    assert code == 201, body
    options = json.dumps({"dataset": json.loads(body)["id"], "options": {"strategy": "DCA", "capital": 1000}})
    code, body = http(f"/v1/runs{query}", auth=auth, data=options.encode())
    assert code == 202, body
    run_id = json.loads(body)["id"]
    for _ in range(240):
        code, body = http(f"/v1/runs/{run_id}{query}", auth=auth)
        assert code == 200, body
        status = json.loads(body)
        if status["state"] in {"succeeded", "failed", "cancelled"}:
            break
        time.sleep(0.5)
    assert status["state"] == "succeeded", status
    assert status["artifacts"].keys() == EXPECTED_ARTIFACTS, status["artifacts"]
    hashes = {}
    for name, path in status["artifacts"].items():
        code, content = http(path, auth=auth)
        assert code == 200 and content, (name, code)
        hashes[name] = hashlib.sha256(content).hexdigest()
    return run_id, status, hashes


def seed_local_mode():
    """Start the default local stack, complete one run, then stop API and worker (README step 1)."""
    run(*BASE_COMPOSE, "up", "-d", "--no-build", "--wait", "--wait-timeout", "90", env={"QBT_PORT": PORT})
    run_id, _, hashes = complete_run()
    run(*BASE_COMPOSE, "stop", "api", "worker")
    return run_id, hashes


def provision_roles():
    admin_sql(Path("apps/platform/provision_shared_roles.sql").read_text())
    passwords = {role: secrets.token_hex(24) for role in ROLES}
    _secrets.extend(passwords.values())
    script = []
    for role, password in passwords.items():
        assert re.fullmatch(r"[0-9a-f]{48}", password)
        script += [f"\\set {role} '{password}'", f"ALTER ROLE {role} PASSWORD :'{role}';"]
    admin_sql("\n".join(script) + "\n")
    dsn = {role: f"postgresql://{role}:{password}@postgres/qbt" for role, password in passwords.items()}
    _secrets.extend(dsn.values())
    return passwords, dsn


def close_bootstrap_sessions():
    # Keep the application guard strict: explicitly close any old fixture
    # connections, and wait for them to disappear before starting services.
    # Match the startup guard, including non-client backends, but never
    # terminate the cluster's internal logical replication launcher.
    bootstrap_sessions = (
        "FROM pg_stat_activity WHERE usename = 'qbt' "
        "AND NOT (backend_type = 'logical replication launcher' AND datid IS NULL)"
    )
    admin_sql(f"SELECT pg_terminate_backend(pid, 5000) {bootstrap_sessions};", role=FIXTURE_ADMIN)
    remaining = admin_sql(f"SELECT count(*) {bootstrap_sessions};", role=FIXTURE_ADMIN)
    assert remaining.strip() == "0", "Bootstrap role still has active sessions after retirement"


def migrate_and_bootstrap(dsn, admin_dsn, *, migrated_volume):
    """Use only the disposable administrator before the bootstrap role is disabled."""
    verify = {"QBT_DB_SCHEMA_MODE": "verify"}
    probe = ("python", "-c", "import sys; sys.path.insert(0, 'apps/platform'); "
             "from shared import initialize_runtime; initialize_runtime(sys.argv[1])")

    # Existing local tables now belong to the migrator, but runtime grants come only from migration.
    refused = one_off(dsn["qbt_api"], *probe, "qbt_api", env=verify)
    reason = b"permission denied" if migrated_volume else b"Platform schema is missing"
    assert refused.returncode and reason in refused.stderr, redact(refused.stderr.decode())

    migrated = one_off(dsn["qbt_migrator"], "python", "apps/platform/migrate_shared_db.py")
    assert migrated.returncode == 0, redact(migrated.stderr.decode())
    owners = admin_sql("SELECT DISTINCT tableowner FROM pg_tables WHERE tablename LIKE 'qbt\\_%'").split()
    assert owners == ["qbt_migrator"], owners

    # Runtime services refuse the bootstrap superuser and each other's roles.
    for wrong in (admin_dsn, dsn["qbt_worker"]):
        refused = one_off(wrong, *probe, "qbt_api", env=verify)
        assert refused.returncode and b"Expected PostgreSQL role qbt_api" in refused.stderr
    refused = one_off(dsn["qbt_api"], *probe, "qbt_worker", env=verify)
    assert refused.returncode and b"Expected PostgreSQL role qbt_worker" in refused.stderr

    manage = ("python", "apps/platform/manage_projects.py")
    created = one_off(dsn["qbt_maintenance"], *manage, "create-account", env=verify)
    assert created.returncode == 0, redact(created.stderr.decode())
    account = json.loads(created.stdout)
    _secrets.append(account["token"])
    bootstrapped = one_off(dsn["qbt_maintenance"], *manage, "bootstrap-owner", account["account_id"], env=verify)
    assert bootstrapped.returncode == 0, redact(bootstrapped.stderr.decode())
    strict = {**verify, "QBT_REQUIRE_BOOTSTRAP_NOLOGIN": "1"}
    for role in ("qbt_api", "qbt_worker"):
        refused = one_off(dsn[role], *probe, role, env=strict)
        assert refused.returncode and BOOTSTRAP_REFUSAL in refused.stderr, redact(refused.stderr.decode())

    # A fixture-only administrator can inspect the locked-down database via
    # the Unix socket. It has no password and is never passed to app services.
    admin_sql(f"CREATE ROLE {FIXTURE_ADMIN} LOGIN SUPERUSER;")
    assert admin_sql("SELECT current_user;", role=FIXTURE_ADMIN).strip() == FIXTURE_ADMIN
    admin_sql("ALTER ROLE qbt NOLOGIN PASSWORD NULL;", role=FIXTURE_ADMIN)
    close_bootstrap_sessions()
    for role in ("qbt_api", "qbt_worker"):
        accepted = one_off(dsn[role], *probe, role, env=strict)
        assert accepted.returncode == 0, redact(accepted.stderr.decode())
    return account["account_id"], account["token"]


def start_shared(dsn, passwords, admin_dsn, init_password):
    service_env = {"QBT_API_DATABASE_URL": dsn["qbt_api"], "QBT_WORKER_DATABASE_URL": dsn["qbt_worker"],
                   "QBT_PORT": PORT, "QBT_SHARED_DB_INIT_PASSWORD": init_password}
    run(*SHARED_COMPOSE, "up", "-d", "--no-build", "--wait", "--wait-timeout", "90", env=service_env)
    ids = {s: run(*BASE_COMPOSE, "ps", "-q", s).stdout.decode().strip() for s in ("api", "worker")}
    expected_roles = {"api": "qbt_api", "worker": "qbt_worker"}
    forbidden = (passwords["qbt_migrator"], passwords["qbt_maintenance"], admin_dsn, init_password)
    for service, container in ids.items():
        env = container_env(container)
        assert env["DATABASE_URL"].startswith(f"postgresql://{expected_roles[service]}:"), service
        assert env["QBT_DB_SCHEMA_MODE"] == "verify", service
        assert env["QBT_REQUIRE_BOOTSTRAP_NOLOGIN"] == "1", service
        leaked = [k for k, v in env.items() if any(secret in v for secret in forbidden)]
        assert not leaked, (service, leaked)
    assert container_env(ids["api"])["QBT_SHARED_ACCESS"] == "1"
    # The override must not widen the API's loopback-only publish.
    bindings = json.loads(run("docker", "inspect", "--format", "{{json .HostConfig.PortBindings}}",
                              ids["api"]).stdout)
    assert bindings == {"8765/tcp": [{"HostIp": "127.0.0.1", "HostPort": PORT}]}, bindings
    return ids


def check_bootstrap_not_reachable(disabled_password):
    # Verify a working network path as each service role, then assert that the
    # disabled bootstrap role cannot authenticate on that same network path.
    probe = (
        "import os, psycopg; from psycopg.conninfo import make_conninfo\n"
        "dsn = os.environ['DATABASE_URL']\n"
        "with psycopg.connect(dsn, connect_timeout=3) as db:\n"
        "    assert db.execute('SELECT 1').fetchone() == (1,)\n"
        "try:\n"
        "    with psycopg.connect(make_conninfo(dsn, user='qbt', "
        "password=os.environ['QBT_SMOKE_BOOTSTRAP_PROBE']), connect_timeout=3):\n"
        "        raise RuntimeError('disabled bootstrap role accepted an application-side connection')\n"
        "except psycopg.OperationalError as e:\n"
        "    assert 'authentication failed' in str(e) or 'not permitted to log in' in str(e)\n"
    )
    for service in ("api", "worker"):
        run(*BASE_COMPOSE, "exec", "-T", "-e", "QBT_SMOKE_BOOTSTRAP_PROBE", service, "python", "-c", probe,
            env={"QBT_SMOKE_BOOTSTRAP_PROBE": disabled_password})


def exercise_shared(owner, seeded_run=None, seeded_hashes=None):
    assert http("/v1/projects")[0] == 401
    assert http("/v1/projects", auth=(owner[0], "wrong-token"))[0] == 401
    code, body = http("/v1/projects", auth=owner)
    assert code == 200, body
    projects = json.loads(body)["projects"]
    assert [(p["id"], p["role"]) for p in projects] == [(LOCAL_PROJECT, "owner")], projects

    query = f"?project={LOCAL_PROJECT}"
    if seeded_run is not None:
        # The local-mode run survives the upgrade byte for byte and is now owner-only.
        code, body = http(f"/v1/runs/{seeded_run}{query}", auth=owner)
        assert code == 200, body
        seeded = json.loads(body)
        assert seeded["state"] == "succeeded", seeded
        for name, path in seeded["artifacts"].items():
            code, content = http(path, auth=owner)
            assert code == 200 and hashlib.sha256(content).hexdigest() == seeded_hashes[name], name
        assert http(seeded["artifacts"]["summary.json"])[0] == 401

    run_id, status, hashes = complete_run(query, auth=owner)
    cli_hash = run(*BASE_COMPOSE, "exec", "-T", "worker", "sha256sum", "/usr/local/bin/qbt").stdout.split()[0]
    assert status["build"] == cli_hash.decode(), (status["build"], cli_hash)
    return run_id, hashes


def check_database_roles(passwords):
    # Relies on each service's pool keeping >= 1 session (QBT_DB_POOL_MIN defaults to 1).
    users = admin_sql("SELECT DISTINCT usename FROM pg_stat_activity WHERE datname = 'qbt' "
                      "AND backend_type = 'client backend' AND pid <> pg_backend_pid()",
                      role=FIXTURE_ADMIN).split()
    assert users and set(users) <= {"qbt_api", "qbt_worker"}, users
    for role in ("qbt_api", "qbt_worker"):
        denied_as(role, passwords[role], "CREATE TABLE public.permission_probe (id integer)")
        denied_as(role, passwords[role], "UPDATE qbt_schema_migrations SET name = name")
    denied_as("qbt_api", passwords["qbt_api"], "DELETE FROM qbt_runs")
    denied_as("qbt_worker", passwords["qbt_worker"], "SELECT token_digest FROM qbt_accounts")


def run_fixture(*, migrated_volume):
    init_password = secrets.token_hex(24)
    _secrets.append(init_password)
    shared_config = {
        "QBT_API_DATABASE_URL": "postgresql://placeholder@postgres/qbt",
        "QBT_WORKER_DATABASE_URL": "postgresql://placeholder@postgres/qbt",
        "QBT_SHARED_DB_INIT_PASSWORD": init_password,
    }
    # Missing variables fail at interpolation. Explicitly providing the local
    # default fails in a disposable one-off container before Postgres starts.
    for name in shared_config:
        env = dict(shared_config)
        env.pop(name)
        missing = run(*SHARED_COMPOSE, "config", "--quiet", env=env, check=False)
        assert missing.returncode and name.encode() in missing.stderr, missing.stderr
    unsafe = run(*SHARED_COMPOSE, "run", "--rm", "--no-deps", "-T", "postgres", "true",
                 env={**shared_config, "QBT_SHARED_DB_INIT_PASSWORD": "qbt-local"}, check=False)
    assert unsafe.returncode and b"must not use the bundled local password" in unsafe.stderr, unsafe.stderr

    if migrated_volume:
        old_password = "qbt-local"
        seeded_run, seeded_hashes = seed_local_mode()
    else:
        old_password = init_password
        run(*SHARED_COMPOSE, "up", "-d", "--wait", "--wait-timeout", "90", "postgres", env=shared_config)
        seeded_run, seeded_hashes = None, None
    admin_dsn = f"postgresql://qbt:{old_password}@postgres/qbt"
    _secrets.append(admin_dsn)
    passwords, dsn = provision_roles()
    owner = migrate_and_bootstrap(dsn, admin_dsn, migrated_volume=migrated_volume)
    start_shared(dsn, passwords, admin_dsn, init_password)
    check_bootstrap_not_reachable(old_password)
    run_id, hashes = exercise_shared(owner, seeded_run, seeded_hashes)
    check_database_roles(passwords)
    print(f"Shared Compose verified ({'migrated' if migrated_volume else 'fresh'} volume): "
          f"run {run_id} completed with {len(hashes)} artifacts.")


def main():
    project = require_fresh_project()
    run_fixture(migrated_volume=True)
    run(*BASE_COMPOSE, "stop", "api", "worker")
    # Keep the migrated fixture for caller diagnostics. Only clean up the
    # second project after require_fresh_project verifies it did not exist.
    second = project + "-fresh"
    os.environ["COMPOSE_PROJECT_NAME"] = second
    try:
        require_fresh_project()
        run("docker", "tag", f"{project}-platform:local", f"{second}-platform:local")
        try:
            run_fixture(migrated_volume=False)
        finally:
            run(*BASE_COMPOSE, "down", "--volumes", check=False)
    finally:
        os.environ["COMPOSE_PROJECT_NAME"] = project


if __name__ == "__main__":
    main()
