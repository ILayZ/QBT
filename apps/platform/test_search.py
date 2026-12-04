"""Integration coverage for immutable platform parameter search runs."""
import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from uuid import uuid4

import pytest

from test_http import BASE, request, upload

BINARY = os.environ.get("QBT_BINARY", "target/release/qbt")
SAMPLE = Path("data/sample_btc_1h.csv")
GRID = {
    "space": [{"id": "lookback", "values": [10, 20]}, {"id": "buy_threshold", "values": [0.01, 0.02]}],
    "method": {"grid": {}},
    "objective": {"metric": "sharpe_ratio", "direction": "maximize"},
}


def wait_for_search(run_id):
    deadline = time.monotonic() + 40
    while time.monotonic() < deadline:
        status = json.loads(request(f"/v1/runs/{run_id}"))
        if status["state"] not in {"queued", "running"}:
            assert status["state"] == "succeeded", status
            return status
        if status["progress"]["unit"] == "trials":
            assert status["progress"]["total"] == 4
            assert 0 <= status["progress"]["completed"] <= 4
        time.sleep(0.1)
    pytest.fail("Search did not finish")


@pytest.mark.db
def test_parameter_search_api(platform_services, tmp_path):
    dataset = upload(SAMPLE.read_bytes())["id"]
    payload = {"dataset": dataset, "options": {"strategy": "MomentumSMA", "capital": 1800}, "search": GRID}
    key = {"Idempotency-Key": str(uuid4())}
    options_bytes = json.dumps(payload).encode()
    validated = json.loads(request("/v1/runs/validate", options_bytes))["resolved_spec"]
    assert set(validated) == {"version", "build", "dataset", "search"}
    original = json.loads(request("/v1/runs", options_bytes, headers=key, expected_status=202))
    assert json.loads(request("/v1/runs", options_bytes, headers=key))["id"] == original["id"]
    status = wait_for_search(original["id"])
    assert status["resolved_spec"] == validated
    assert set(status["artifacts"]) == {"report.html", "search.json"}
    artifact = request(status["artifacts"]["search.json"])
    assert len(json.loads(artifact)["trials"]) == 4
    spec, output = tmp_path / "spec.json", tmp_path / "search.json"
    spec.write_text(json.dumps(validated["search"]))
    progress = tmp_path / "progress.json"
    subprocess.run([BINARY, "search", "--input", str(SAMPLE), "--spec", str(spec), "--output",
                    str(output), "--workers", "2"],
                   env={**os.environ, "QBT_PROGRESS_FILE": str(progress)}, check=True)
    assert json.loads(progress.read_text()) == {
        "stage": "simulating", "work": {"unit": "trials", "completed": 4, "total": 4},
    }
    validated_cli = subprocess.check_output([BINARY, "search", "--validate-only", "--input", str(SAMPLE),
                                             "--spec", str(spec)])
    assert json.loads(validated_cli) == validated["search"]
    assert output.read_bytes() == artifact
    html = request(status["artifacts"]["report.html"])
    assert b"QBT Search Report" in html and b"Heatmap" in html and b"trial-3" in html
    history = json.loads(request("/v1/runs"))["runs"]
    assert next(row for row in history if row["id"] == original["id"])["search"]
    repeat = json.loads(request(f"/v1/runs/{status['id']}/repeat", b"", expected_status=202))
    repeated = wait_for_search(repeat["id"])
    assert repeated["resolved_spec"] == validated
    assert request(repeated["artifacts"]["search.json"]) == artifact
    copy = {**payload, "options": {**payload["options"], "capital": 1950}, "origin_run_id": original["id"]}
    changed = json.loads(request("/v1/runs", json.dumps(copy).encode(), expected_status=202))
    changed = wait_for_search(changed["id"])
    assert changed["origin_kind"] == "copy"
    assert changed["resolved_spec"]["search"]["config"]["initial_capital"] == 1950

    windows = {"train_months": 1, "test_months": 1, "step_months": 1}
    oversized = [{"id": "lookback", "range": {"start": 2, "stop": 21, "step": 1}},
                 {"id": "buy_threshold", "range": {"start": 0.01, "stop": 0.15, "step": 0.01}}]
    for invalid in (
        {**payload, "windows": windows},
        {**payload, "options": {"strategy": "all"}},
        {**payload, "search": {**GRID, "space": oversized}},
        {**payload, "search": {**GRID, "max_trials": 201}},
        {**payload, "search": {**GRID, "method": {"random": {"seed": 1, "samples": 201}}}},
        {**payload, "search": {**GRID, "unknown": 1}},
    ):
        detail = json.loads(request("/v1/runs", json.dumps(invalid).encode(), expected_status=422))["detail"]
        if invalid.get("search", {}).get("space") == oversized:
            assert detail == "Search exceeds QBT_MAX_SEARCH_TRIALS=200"


@pytest.mark.db
@pytest.mark.browser
def test_parameter_search_browser(platform_services):
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=shutil.which("google-chrome") or shutil.which("chromium"))
        try:
            page = browser.new_page(viewport={"width": 390, "height": 844})
            page.goto(BASE)
            evaluation = page.get_by_label("Evaluation")
            evaluation.select_option("search")
            page.get_by_label("Strategy", exact=True).select_option("MomentumSMA")
            expect(page.locator("#search-parameters")).to_contain_text("buy_threshold")
            page.get_by_label("Market data").set_input_files(str(SAMPLE))
            editor = page.get_by_label("Search specification (JSON)")
            editor.fill(json.dumps(GRID))
            page.get_by_role("button", name="Start backtest").click()
            expect(page.get_by_role("heading", name="Top parameter trials")).to_be_visible(timeout=30_000)
            expect(page.locator("#search-rows tr")).to_have_count(4)
            expect(page.get_by_role("link", name="Download HTML heatmap")).to_be_visible()
            expect(page.locator("#past-runs").get_by_text("Search", exact=False).first).to_be_visible()
            page.get_by_role("button", name="Edit a copy").click()
            expect(evaluation).to_have_value("search")
            assert json.loads(editor.input_value()) == GRID
        finally:
            browser.close()


@pytest.mark.db
def test_parameter_search_shared_quota_and_cancellation(monkeypatch):
    from shared import LOCAL_PROJECT_ID
    from test_project_isolation import call, isolated_database, manage, running_services

    with isolated_database():
        owner, other = manage("create-account"), manage("create-account")
        local = str(LOCAL_PROJECT_ID)
        manage("bootstrap-owner", owner["account_id"])
        second = manage("create-project", "Second", other["account_id"])["project_id"]
        monkeypatch.setenv("QBT_MAX_ACTIVE_RUNS_PER_PROJECT", "1")
        monkeypatch.setenv("QBT_MAX_SEARCH_TRIALS", "4")
        with running_services(shared=True) as base:
            dataset = call(base, "/v1/datasets", method="POST", status=201, raw=SAMPLE.read_bytes(),
                           headers={"Content-Type": "text/csv"}, account=owner, project=local)["id"]
            payload = {"dataset": dataset, "options": {"strategy": "MomentumSMA"}, "search": GRID}
            invalid = {**payload, "search": {**GRID, "max_trials": 5}}
            detail = call(base, "/v1/runs", method="POST", status=422, payload=invalid,
                          account=owner, project=local)["detail"]
            assert "Search exceeds QBT_MAX_SEARCH_TRIALS=4" in detail
            job = call(base, "/v1/runs", method="POST", status=202, payload=payload, account=owner, project=local)
            path = f"/v1/runs/{job['id']}"
            assert call(base, path, account=owner, project=local)["resolved_spec"]["search"]["max_trials"] == 4
            call(base, "/v1/runs", method="POST", status=429, payload=payload, account=owner, project=local)
            call(base, path, status=404, account=other, project=second)
            call(base, path + "/repeat", method="POST", status=404, account=other, project=second)
            call(base, path + "/cancel", method="POST", status=404, account=other, project=second)
            call(base, path + "/cancel", method="POST", status=200, account=owner, project=local)
            result = call(base, path, account=owner, project=local)
            assert result["state"] == "cancelled" and not result["artifacts"]
            call(base, "/v1/runs", method="POST", status=202, payload=payload, account=owner, project=local)
