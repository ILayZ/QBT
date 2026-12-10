"""Observability regressions without a database or S3 service."""

import json
import logging
from contextlib import nullcontext
from uuid import uuid4

import pytest
from botocore.exceptions import ClientError
from fastapi.testclient import TestClient

import object_storage as storage
import shared
import worker


@pytest.mark.parametrize("shared_access", [False, True])
def test_unhandled_ui_error_preserves_security_headers_and_request_context(monkeypatch, capsys, shared_access):
    import api

    monkeypatch.setenv("QBT_ALLOWED_HOSTS", "testserver")
    monkeypatch.setenv("QBT_LOG_FORMAT", "json")
    monkeypatch.setattr(api, "database_pool", lambda **_kwargs: nullcontext())
    monkeypatch.setattr(api, "initialize_runtime", lambda _role: None)
    monkeypatch.setattr(api, "access_mode", lambda: shared_access)

    async def unavailable(*_args):
        raise RuntimeError("internal detail: data@example.test")

    monkeypatch.setattr(api.StaticFiles, "get_response", unavailable)
    with TestClient(api.app) as client:
        response = client.get("/ui/index.html", headers={"X-Request-ID": "safe-correlation"})
    assert response.status_code == 500
    assert response.text == "Internal Server Error"
    assert response.headers["X-Request-ID"] == "safe-correlation"
    assert response.headers["Cache-Control"] == "private, no-store"
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.headers["Referrer-Policy"] == "no-referrer"
    assert response.headers["Content-Security-Policy"] == "default-src 'self'; frame-ancestors 'none'"
    output = capsys.readouterr().err
    assert "data@example.test" not in output
    logs = [json.loads(line) for line in output.splitlines()]
    assert [(entry["msg"], entry["request_id"], entry["status"]) for entry in logs] == [
        ("unexpected_error", "safe-correlation", 500),
        ("request", "safe-correlation", 500),
    ]
    assert logs[0]["exception_type"] == "RuntimeError"
    assert logs[0]["route"] == "/ui"


def test_storage_retry_logs_safe_category_without_marking_terminal_failure(monkeypatch, caplog):
    def fail_put(**_kwargs):
        raise ClientError({
            "Error": {"Code": "UntrustedProviderCode", "Message": "secret provider detail"},
            "ResponseMetadata": {"HTTPStatusCode": 403},
        }, "PutObject")

    class Client:
        put_object = staticmethod(fail_put)

    store = storage.S3Store(Client(), "bucket")
    run = {"id": uuid4(), "project_id": uuid4()}
    monkeypatch.setattr(worker, "simulate", lambda *_args: True)

    def publish(*_args, **_kwargs):
        store.put("key", b"report", "text/plain")

    monkeypatch.setattr(worker, "finish", publish)
    with caplog.at_level(logging.WARNING, logger="qbt.worker"):
        worker.process(run, worker.Settings())
    [record] = caplog.records
    data = json.loads(shared.JsonLogFormatter().format(record))
    assert data["msg"] == "storage_retry"
    assert data["run_id"] == str(run["id"])
    assert data["project_id"] == str(run["project_id"])
    assert data["storage_operation"] == "put"
    assert data["storage_failure"] == "access_denied"
    assert data["exception_type"] == "ClientError"
    assert "error_class" not in data
    assert "exception" not in data
    assert "secret provider detail" not in str(data) and "UntrustedProviderCode" not in str(data)


def test_build_id_hashes_only_when_binary_identity_changes(monkeypatch, tmp_path):
    binary = tmp_path / "qbt"
    binary.write_bytes(b"abc")
    monkeypatch.setattr(shared, "BINARY", binary)
    monkeypatch.setattr(shared, "_build_fingerprint", None)
    actual_hash = shared.hashlib.file_digest
    calls = []

    def count(*args):
        calls.append(True)
        return actual_hash(*args)

    monkeypatch.setattr(shared.hashlib, "file_digest", count)
    original = shared.build_id()
    assert shared.build_id() == original
    assert len(calls) == 1
    binary.write_bytes(b"xyz")
    digest = shared.build_id()
    assert digest != original
    assert shared.build_id() == digest
    assert len(calls) == 2

    replacement = tmp_path / "replacement"
    replacement.write_bytes(b"abc")
    replacement.replace(binary)
    assert shared.build_id() == original
    assert len(calls) == 3
