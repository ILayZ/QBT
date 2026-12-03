"""Integration coverage for cancellation, using an isolated build so claiming is deterministic."""
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from uuid import uuid4

import pytest
from playwright.sync_api import expect, sync_playwright
from psycopg.types.json import Jsonb

from shared import LOCAL_PROJECT_ID, connect

pytestmark = [pytest.mark.db, pytest.mark.browser]
BASE = "http://127.0.0.1:8765"


def enqueue(build, dataset):
    run_id = uuid4()
    with connect() as db:
        db.execute("INSERT INTO qbt_runs (id, project_id, dataset, build, options) VALUES (%s, %s, %s, %s, %s)",
                   (run_id, LOCAL_PROJECT_ID, dataset, build, Jsonb({"strategy": "DCA", "capital": 100})))
    return f"{BASE}/v1/runs/{run_id}"


def wait_until(predicate):
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.1)
    raise AssertionError("Timed out waiting for worker")


def run(tmp, playwright):
    binary = Path(tmp) / "qbt-test"
    pidfile = Path(tmp) / "child.pid"
    binary.write_text(f"""#!/usr/bin/env python3
import os, sys, time
from pathlib import Path
Path(sys.argv[sys.argv.index('--output') + 1]).write_text('partial')
Path(os.environ["QBT_PROGRESS_FILE"]).write_text(
    '{{"stage":"simulating","work":{{"unit":"bars","completed":1,"total":10}}}}'
)
Path({str(pidfile)!r}).write_text(str(os.getpid()))
time.sleep(120)
""")
    binary.chmod(0o755)
    build = hashlib.sha256(binary.read_bytes()).hexdigest()
    browser = playwright.chromium.launch(executable_path=shutil.which("google-chrome") or shutil.which("chromium"))
    page = browser.new_page()
    http = page.request
    dataset = http.post(f"{BASE}/v1/datasets", headers={"Content-Type": "text/csv", "X-QBT-Request": "1"},
                        data=Path("data/sample_btc_1h.csv").read_bytes()).json()["id"]
    headers = {"X-QBT-Request": "1"}
    response = http.post(
        f"{BASE}/v1/runs", headers=headers, data={"dataset": dataset, "options": {"strategy": "DCA"}},
    )
    assert response.status == 202, response.text()
    completed = response.json()["id"]
    wait_until(lambda: http.get(f"{BASE}/v1/runs/{completed}").json()["state"] == "succeeded")

    queued = enqueue(build, dataset)
    page.goto(BASE + "/?run=" + queued.rsplit("/", 1)[1])
    meter = page.get_by_role("progressbar", name="Run progress")
    expect(page.get_by_text("Waiting for a worker")).to_be_visible()
    expect(meter).to_be_visible()
    assert meter.get_attribute("value") is None
    page.get_by_role("button", name="Cancel run").click()
    expect(page.get_by_role("status")).to_have_text("cancelled")
    expect(meter).to_be_hidden()
    assert http.post(queued + "/cancel", headers={"X-QBT-Request": "1"}).ok
    assert http.get(queued).json()["artifacts"] == {}

    running = enqueue(build, dataset)
    worker = subprocess.Popen([sys.executable, str(Path(__file__).with_name("worker.py"))],
                              env={**os.environ, "QBT_BINARY": str(binary)})
    try:
        wait_until(lambda: pidfile.exists() and pidfile.stat().st_size > 0)
        pid = int(pidfile.read_text())
        page.goto(BASE + "/?run=" + running.rsplit("/", 1)[1])
        expect(page.get_by_text("Attempt 1 · Executing simulation")).to_be_visible()
        expect(meter).to_have_attribute("value", "1")
        expect(page.get_by_text("1 of 10 bars")).to_be_visible()
        assert http.get(running).json()["state"] == "running"
        assert http.post(running + "/cancel", headers={"X-QBT-Request": "1"}).ok
        expect(page.get_by_role("status")).to_have_text("cancelled")
        expect(meter).to_be_hidden()
        wait_until(lambda: not Path(f"/proc/{pid}").exists())
        assert http.get(running).json()["state"] == "cancelled"
        assert http.get(running + "/artifacts/report.html").status == 404
        assert worker.poll() is None
        assert http.post(f"{BASE}/v1/runs/{completed}/cancel", headers={"X-QBT-Request": "1"}).status == 409
        assert http.get(f"{BASE}/v1/runs/{completed}/artifacts/report.html").ok
    finally:
        worker.terminate()
        worker.wait(timeout=10)
        browser.close()


def main():
    with tempfile.TemporaryDirectory() as tmp, sync_playwright() as playwright:
        run(tmp, playwright)


def test_platform_cancel(platform_services):
    main()


if __name__ == "__main__":
    main()
