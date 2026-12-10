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


def test_paired_restore_creates_evidence_only_after_verified_success(monkeypatch, tmp_path):
    import json

    destination = tmp_path / "evidence.json"
    payload = {"schema_version": 1, "scope": "disposable_loopback_fixture", "checks": {"exact_repeat": True}}
    monkeypatch.setenv("QBT_TEST_RESTORE_ADMIN_DSN", "unused")
    monkeypatch.setenv("QBT_TEST_RESTORE_S3_ENDPOINT", "unused")
    fixture = SimpleNamespace(
        sql=Mock(), client=Mock(), clean_bucket=Mock(), verify=Mock(return_value=payload), logs=[],
    )
    monkeypatch.setattr(restore, "Fixture", lambda *_args: fixture)

    fixture.verify.side_effect = RuntimeError("recovery failed")
    with pytest.raises(RuntimeError, match="recovery failed"):
        restore.main(["--evidence", str(destination)])
    assert not destination.exists()
    fixture.verify.side_effect = None
    restore.main(["--evidence", str(destination)])
    assert json.loads(destination.read_text()) == payload

    fixture.verify.return_value = {"checks": {"modified": True}}
    with pytest.raises(FileExistsError):
        restore.main(["--evidence", str(destination)])
    assert json.loads(destination.read_text()) == payload


def test_paired_restore_rejects_nonloopback_libpq_hostaddr_before_starting(tmp_path):
    with pytest.raises(ValueError, match="loopback"):
        restore.Fixture(
            tmp_path, "host=localhost hostaddr=192.0.2.1 user=fixture", "http://127.0.0.1:19003",
        )


@pytest.mark.parametrize("rehearsal_fails", [False, True])
def test_cleanup_failure_is_reported_without_clean_success_or_overwriting_cause(
    monkeypatch, tmp_path, capsys, rehearsal_fails,
):
    destination = tmp_path / "evidence.json"
    old_error = ValueError("original rehearsal error")
    fixture = SimpleNamespace(
        sql=Mock(), client=Mock(), logs=[],
        verify=Mock(return_value={}, side_effect=old_error if rehearsal_fails else None),
        clean_bucket=Mock(side_effect=[RuntimeError("backend connection details"), None, None]),
    )
    monkeypatch.setenv("QBT_TEST_RESTORE_ADMIN_DSN", "unused")
    monkeypatch.setenv("QBT_TEST_RESTORE_S3_ENDPOINT", "unused")
    monkeypatch.setattr(restore, "Fixture", lambda *_args: fixture)

    with pytest.raises(ValueError if rehearsal_fails else RuntimeError) as failure:
        restore.main(["--evidence", str(destination)])
    assert not destination.exists()
    output = capsys.readouterr()
    assert "checks passed" not in output.out
    assert "bucket qbt-restore-empty-" in output.err
    assert "backend connection details" not in output.err
    assert fixture.clean_bucket.call_count == 3
    assert fixture.sql.call_count == 4  # Still attempts both database drops.
    if rehearsal_fails:
        assert failure.value is old_error
        assert any("cleanup failed" in note for note in old_error.__notes__)


def test_migration_probe_surfaces_failed_future_before_wait_timeout(monkeypatch):
    holder = Mock()
    migrator = Mock()
    holder.__enter__ = Mock(return_value=holder)
    holder.__exit__ = Mock(return_value=False)
    migrator.__enter__ = Mock(return_value=migrator)
    migrator.__exit__ = Mock(return_value=False)
    monkeypatch.setattr(restore.psycopg, "connect", Mock(side_effect=[holder, migrator]))
    error = RuntimeError("DDL rejected")
    monkeypatch.setattr(restore, "apply_migrations", Mock(side_effect=error))
    holder.execute.return_value.fetchone.return_value = (False,)
    monkeypatch.setattr(restore, "make_conninfo", Mock(return_value="local fixture"))
    fixture = SimpleNamespace(admin="local fixture")

    with pytest.raises(RuntimeError) as failure:
        restore.Fixture.migration_lock_probe(fixture, "restored")
    assert failure.value is error
    holder.rollback.assert_called_once()
