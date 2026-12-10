"""Small regressions for the opt-in service benchmark."""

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
