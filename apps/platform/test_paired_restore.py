"""Check that the restore rehearsal reports failures before deleting its logs."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import check_paired_restore as restore


def test_paired_restore_failure_preserves_cause_and_prints_tails(monkeypatch, capsys):
    monkeypatch.setenv("QBT_TEST_RESTORE_ADMIN_DSN", "unused")
    monkeypatch.setenv("QBT_TEST_RESTORE_S3_ENDPOINT", "unused")
    original_error = RuntimeError("restore assertion failed")

    def fail_restore(*_args):
        raise original_error

    def fake_fixture(path, *_args):
        api_log = path / "restored-api.log"
        api_log.write_text("outside tail\n" + "\n".join(f"api line {index}" for index in range(25)))
        worker_log = path / "restored-worker.log"
        worker_log.write_text("worker stopped\n")
        return SimpleNamespace(
            sql=Mock(), client=Mock(), clean_bucket=Mock(), verify=fail_restore,
            logs=[api_log, path / "unavailable.log", worker_log],
        )

    monkeypatch.setattr(restore, "Fixture", fake_fixture)
    with pytest.raises(RuntimeError) as failure:
        restore.main()
    assert failure.value is original_error

    stderr = capsys.readouterr().err
    assert "--- restored-api.log ---" in stderr
    assert "api line 0\n" in stderr and "api line 24\n" in stderr
    assert "outside tail" not in stderr
    assert "Could not read log:" in stderr
    assert "--- restored-worker.log ---\nworker stopped\n" in stderr
