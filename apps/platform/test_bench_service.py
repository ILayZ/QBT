"""Small regressions for the opt-in service benchmark."""

import os
from queue import SimpleQueue
from unittest.mock import Mock

import pytest

import bench_service
from bench_service import NoRedirect, clean_environment, distribution, http


def test_nearest_rank_p95_and_sample_count():
    report = distribution(range(20, 0, -1))
    assert report == {"samples": 20, "min": 1, "median": 10.5, "p95": 19, "max": 20}
    with pytest.raises(ValueError, match="No observations"):
        distribution([])


def test_service_probe_refuses_external_paths_and_redirects():
    with pytest.raises(ValueError, match="relative"):
        http(1, "https://example.test/metrics")
    with pytest.raises(ValueError, match="relative"):
        http(1, "//example.test/metrics")
    assert NoRedirect().redirect_request(None, None, 302, "", {}, "https://example.test/") is None


def test_subprocess_environment_excludes_service_configuration(monkeypatch):
    for env in ("DATABASE_URL", "PGHOSTADDR", "AWS_PROFILE", "QBT_OBJECT_ENDPOINT", "HTTPS_PROXY"):
        monkeypatch.setenv(env, "not-for-the-benchmark")
        assert env not in clean_environment()


def test_postgres_initialization_passes_password_through_stdin(monkeypatch, tmp_path):
    def invoke(command, **kwargs):
        assert "--pwfile=/dev/stdin" in command
        assert all("test-placeholder" not in str(arg) for arg in command)
        assert kwargs["input"] == "test-placeholder\n"
        assert kwargs["text"] is True
        assert all("test-placeholder" not in value for value in kwargs["env"].values())

    monkeypatch.setattr(bench_service.subprocess, "run", invoke)
    bench_service.initialize_postgres(tmp_path, tmp_path, "test-placeholder", {})
    assert list(tmp_path.iterdir()) == []  # No local password file is created by the harness.


def test_observer_reads_only_incrementally_acknowledged_run_ids(monkeypatch):
    acknowledgements = SimpleQueue()
    first = "00000000-0000-0000-0000-000000000001"
    second = "00000000-0000-0000-0000-000000000002"
    expected_reads = iter([[first], [first, second]])

    class DB:
        def execute(self, query, params=()):
            if "FROM qbt_runs" in query:
                assert "WHERE id = ANY(%s::uuid[])" in query
                assert params == (next(expected_reads),)
                self.ids = params[0]
            else:
                assert "FROM pg_stat_activity" in query
            return self

        def fetchall(self):
            return [{"id": run_id, "state": "succeeded", "attempts": 1} for run_id in self.ids]

        def fetchone(self):
            return {"n": 2}

    def poll(_):
        acknowledgements.put(next(to_acknowledge))

    to_acknowledge = iter([first, second])
    monkeypatch.setattr(bench_service.time, "sleep", poll)
    monkeypatch.setattr(bench_service, "http", lambda *_: b'qbt_queue_oldest_seconds 0\nqbt_runs{state="queued"} 1')
    rows, _ = bench_service.observe(DB(), 1, 2, {}, acknowledged=acknowledgements)
    assert [row["id"] for row in rows] == [first, second]
    assert list(expected_reads) == []


@pytest.mark.parametrize(("bars", "valid"), [(1, False), (2, True)])
def test_cli_validates_minimum_bars_before_starting_stack(monkeypatch, tmp_path, capsys, bars, valid):
    # The CLI intentionally scrubs its environment. Exercise that behavior on a
    # private copy rather than clearing the pytest process environment.
    process_env = os.environ.copy()
    cli_os = Mock(wraps=os)
    cli_os.environ = process_env.copy()
    cli_os.environ["DATABASE_URL"] = "excluded-test-dsn"
    monkeypatch.setattr(bench_service, "os", cli_os)
    monkeypatch.setattr(bench_service.sys, "platform", "linux")
    monkeypatch.setattr(bench_service.sys, "argv", [
        "bench_service", "--bars", str(bars), "--qbt", "/unused", "--pg-bin", "/unused",
        "--rustfs", "/unused", "--out", str(tmp_path / "report.json"),
    ])

    class RunnerReached(Exception):
        pass

    def stop_after_validation(*_args, **_kwargs):
        raise RunnerReached

    monkeypatch.setattr(bench_service, "run", stop_after_validation)
    monkeypatch.setattr(bench_service, "file_digest", lambda _path: "fixture")
    with pytest.raises(RunnerReached if valid else SystemExit) as exc:
        bench_service.main()
    assert os.environ == process_env
    if valid:
        assert "DATABASE_URL" not in cli_os.environ
    else:
        assert exc.value.code == 2
        assert "bars 2..100000" in capsys.readouterr().err
