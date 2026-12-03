"""Platform dependency markers and lifecycle of the live API/worker stack."""

import os
import subprocess
import sys
import time
from pathlib import Path
from urllib.request import urlopen

import pytest

DB_MODULES = {
    "test_browser.py", "test_cancel.py", "test_cli_concurrency.py", "test_http.py",
    "test_migrations.py", "test_project_isolation.py", "test_quotas.py",
    "test_retention.py", "test_stale_builds.py",
}
BROWSER_MODULES = {"test_browser.py", "test_cancel.py", "test_project_isolation.py"}


def pytest_collection_modifyitems(items):
    for item in items:
        module = item.path.name
        cls = getattr(item, "cls", None)
        if (module in DB_MODULES
                or item.name == "test_market_data_storage"
                or cls and cls.__name__ in {"StorageDatabaseTest", "WorkerRecoveryTest"}):
            item.add_marker(pytest.mark.db)
        if module in BROWSER_MODULES:
            item.add_marker(pytest.mark.browser)
        if item.name == "test_private_provider_preserves_immutable_objects_and_expires_links":
            item.add_marker(pytest.mark.s3)
        if module == "test_compose.py":
            item.add_marker(pytest.mark.compose)


def wait_until_ready(processes=(), api_log=None):
    for _ in range(100):
        if any(process.poll() is not None for process in processes):
            return False
        try:
            with urlopen("http://127.0.0.1:8765/healthz", timeout=1) as response:
                if response.status == 200 and (
                    api_log is None or "Uvicorn running on" in api_log.read_text(errors="replace")
                ):
                    return True
        except OSError:
            pass
        time.sleep(0.2)
    return False


@pytest.fixture(scope="session")
def platform_services(tmp_path_factory):
    if os.environ.get("QBT_TEST_REUSE_SERVICES") == "1":
        if not wait_until_ready():
            pytest.fail("The external QBT API did not become ready on 127.0.0.1:8765")
        yield
        return

    root = Path(__file__).resolve().parents[2]
    directory = tmp_path_factory.mktemp("platform")
    logs = {"api": directory / "api.log", "worker": directory / "worker.log"}
    commands = {
        "api": [sys.executable, "-m", "uvicorn", "api:app", "--app-dir", "apps/platform",
                "--host", "127.0.0.1", "--port", "8765"],
        "worker": [sys.executable, "apps/platform/worker.py"],
    }
    processes = []
    try:
        for name, command in commands.items():
            with logs[name].open("wb") as stream:
                processes.append(subprocess.Popen(command, cwd=root, stdout=stream, stderr=subprocess.STDOUT))

        if not wait_until_ready(processes, logs["api"]):
            log_text = "\n".join(f"{name}:\n{path.read_text(errors='replace')}" for name, path in logs.items())
            pytest.fail(f"Platform did not become ready:\n{log_text}")
        yield
    finally:
        for process in processes:
            if process.poll() is None:
                process.terminate()
        for process in processes:
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
