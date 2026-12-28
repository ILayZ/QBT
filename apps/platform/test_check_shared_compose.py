"""The shared Compose check refuses unsafe projects before it mutates anything."""

import subprocess
from unittest.mock import patch

import pytest

import check_shared_compose as check


def fake_docker(existing=b""):
    calls = []

    def run(*args, **kwargs):
        calls.append(args)
        if args[:2] == ("docker", "ps") or args[:3] == ("docker", "volume", "ls"):
            return subprocess.CompletedProcess(args, 0, existing, b"")
        raise AssertionError(f"unexpected command before the project guard passed: {args[:4]}")

    return calls, run


def assert_nothing_mutated(calls):
    for args in calls:
        assert "up" not in args and "exec" not in args and "run" not in args, args


@pytest.mark.parametrize("project", [None, "", "  ", "qbt"])
def test_rejects_missing_or_default_project(monkeypatch, project):
    if project is None:
        monkeypatch.delenv("COMPOSE_PROJECT_NAME", raising=False)
    else:
        monkeypatch.setenv("COMPOSE_PROJECT_NAME", project)
    calls, run = fake_docker()
    with patch.object(check, "run", run), pytest.raises(SystemExit, match="fresh disposable project"):
        check.main()
    assert calls == []


@pytest.mark.parametrize("kind", ["ps", "volume"])
def test_rejects_project_with_existing_resources(monkeypatch, kind):
    monkeypatch.setenv("COMPOSE_PROJECT_NAME", "qbt-reused")
    calls = []

    def run(*args, **kwargs):
        calls.append(args)
        hit = (kind == "ps" and args[:2] == ("docker", "ps")) or (kind == "volume" and args[1] == "volume")
        return subprocess.CompletedProcess(args, 0, b"abc123\n" if hit else b"", b"")

    with patch.object(check, "run", run), pytest.raises(SystemExit, match="already has containers or volumes"):
        check.main()
    assert_nothing_mutated(calls)
    assert all("label=com.docker.compose.project=qbt-reused" in args for args in calls)


def test_fresh_project_passes_guard(monkeypatch):
    monkeypatch.setenv("COMPOSE_PROJECT_NAME", "qbt-fresh")
    calls, run = fake_docker()
    with patch.object(check, "run", run):
        assert check.require_fresh_project() == "qbt-fresh"
    assert_nothing_mutated(calls)


def test_timeout_does_not_echo_arguments():
    def boom(*args, **kwargs):
        raise subprocess.TimeoutExpired(cmd=["psql", "secret-password"], timeout=1, output=b"secret-password")

    with patch.object(subprocess, "run", boom), pytest.raises(RuntimeError) as error:
        check.run("docker", "compose", "exec", "-T", "postgres", "psql", "secret-password")
    assert "secret-password" not in str(error.value)
    assert error.value.__cause__ is None and error.value.__suppress_context__


def test_failure_output_is_redacted(monkeypatch):
    monkeypatch.setattr(check, "_secrets", ["s3cr3t"])
    failed = subprocess.CompletedProcess([], 1, b"", b"could not connect as qbt_api:s3cr3t@postgres")
    with patch.object(subprocess, "run", return_value=failed), pytest.raises(RuntimeError) as error:
        check.run("docker", "compose", "run")
    assert "s3cr3t" not in str(error.value) and "[redacted]" in str(error.value)


def test_bootstrap_cleanup_waits_and_checks_only_fixture_role(monkeypatch):
    queries = []

    def sql(query, *, role):
        assert role == check.FIXTURE_ADMIN
        queries.append(query)
        return "t\n" if "pg_terminate_backend" in query else "0\n"

    monkeypatch.setattr(check, "admin_sql", sql)
    check.close_bootstrap_sessions()
    assert len(queries) == 2
    assert "pg_terminate_backend(pid, 5000)" in queries[0]
    assert all("usename = 'qbt'" in query for query in queries)
    assert queries[0].split(" FROM ", 1)[1] == queries[1].split(" FROM ", 1)[1]
    assert "NOT (backend_type = 'logical replication launcher' AND datid IS NULL)" in queries[0]


def test_bootstrap_cleanup_rejects_remaining_session(monkeypatch):
    monkeypatch.setattr(check, "admin_sql", lambda *args, **kwargs: "1\n")
    with pytest.raises(AssertionError, match="still has active sessions"):
        check.close_bootstrap_sessions()
