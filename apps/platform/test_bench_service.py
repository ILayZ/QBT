"""Small regressions for the opt-in service benchmark."""

import pytest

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
