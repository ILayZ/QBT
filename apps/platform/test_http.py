"""End-to-end check against a running API and worker using the release binary."""
import csv
import hashlib
import json
import logging
import os
import subprocess
import tempfile
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from math import isclose
from pathlib import Path
from threading import Barrier
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import uuid4

import pytest
from fastapi import Request as ASGIRequest
from fastapi.testclient import TestClient
from prometheus_client.parser import text_string_to_metric_families

from migrations import MIGRATIONS
from parity_test_support import sample_comparison_artifacts
from shared import LOCAL_PROJECT_ID, JsonLogFormatter, connect
from test_migrations import scratch_database

pytestmark = pytest.mark.db
FIXTURES = Path(__file__).with_name("fixtures")
PARQUET = "application/vnd.apache.parquet"

BASE = "http://127.0.0.1:8765"
BINARY = os.environ.get("QBT_BINARY", "target/release/qbt")


def request(path, data=None, content_type="application/json", headers=None, expected_status=None):
    headers = {"Content-Type": content_type, "X-QBT-Request": "1", **(headers or {})}
    try:
        with urlopen(Request(BASE + path, data=data, headers=headers), timeout=10) as response:
            if expected_status is not None:
                assert response.status == expected_status
            return response.read()
    except HTTPError as exc:
        if exc.code != expected_status:
            raise
        with exc:
            return exc.read()


def run(dataset, expected, options, **settings):
    payload = json.dumps({"dataset": dataset, "options": options, **settings}).encode()
    job = json.loads(request("/v1/runs", payload))
    url = "/v1/runs/" + job["id"]
    assert job["state"] == "queued"
    for _ in range(120):
        status = json.loads(request(url))
        if status["state"] in ("failed", "succeeded"):
            break
        time.sleep(0.5)
    assert status["state"] == expected, status
    return status


def verify_run_validation(dataset, options):
    with connect() as db:
        before = db.execute("SELECT count(*) AS count FROM qbt_runs").fetchone()["count"]

    path = "/v1/runs/validate"
    payload = {"dataset": dataset, "options": options}
    validation = json.loads(request(path, json.dumps(payload).encode(), expected_status=200))
    assert validation["valid"] is True
    assert validation["resolved_spec"]["dataset"]["id"] == dataset

    invalid_fee = {**payload, "options": {"fee": 2}}
    request(path, json.dumps(invalid_fee).encode(), expected_status=422)
    unknown_dataset = {**payload, "dataset": "0" * 64}
    request(path, json.dumps(unknown_dataset).encode(), expected_status=404)

    with connect() as db:
        after = db.execute("SELECT count(*) AS count FROM qbt_runs").fetchone()["count"]
    assert after == before
    return validation["resolved_spec"]


def verify_idempotency():
    source = Path("data/sample_btc_1h.csv").read_bytes()
    dataset = json.loads(request("/v1/datasets", source, "text/csv"))["id"]
    other_dataset = upload((FIXTURES / "hourly.csv").read_bytes())["id"]
    key = uuid4().hex
    payload = {"dataset": dataset}
    equivalent = {"options": {"daily_limit": None, "capital": 10000.0, "strategy": "DCA"}, **payload}

    def submit(body, key, expected=202):
        headers = {} if key is None else {"Idempotency-Key": key}
        return json.loads(request("/v1/runs", json.dumps(body).encode(), headers=headers, expected_status=expected))

    start = Barrier(8, timeout=10)

    def concurrent_submit(index):
        start.wait()
        return submit(payload if index % 2 else equivalent, key)

    with ThreadPoolExecutor(max_workers=8) as executor:
        ids = {job["id"] for job in executor.map(concurrent_submit, range(8))}
    assert len(ids) == 1, ids
    run_id = ids.pop()

    deadline = time.monotonic() + 30
    while True:
        state = json.loads(request(f"/v1/runs/{run_id}"))["state"]
        if state in {"succeeded", "failed", "cancelled"} or time.monotonic() >= deadline:
            break
        time.sleep(0.1)
    assert state == "succeeded", state
    assert submit(equivalent, key) == {"id": run_id, "state": "succeeded"}
    submit({"dataset": dataset, "options": {"capital": 11000}}, key, 409)
    submit({"dataset": other_dataset}, key, 409)
    submit({"dataset": "0" * 64}, key, 409)
    copy = {**payload, "origin_run_id": run_id}
    submit(copy, key, 409)
    copy_key = uuid4().hex
    copy_id = submit(copy, copy_key)["id"]
    assert submit(copy, copy_key)["id"] == copy_id != run_id
    submit(payload, copy_key, 409)
    with connect() as db:
        rows = db.execute("SELECT id, attempts FROM qbt_runs WHERE idempotency_key = %s", (key,)).fetchall()
    assert len(rows) == 1 and str(rows[0]["id"]) == run_id and rows[0]["attempts"] == 1, rows

    for invalid in ("", "x" * 129, "has space", "one,two"):
        submit(payload, invalid, 422)
    fresh_key = "z" * 96 + uuid4().hex
    submit({"dataset": "0" * 64}, fresh_key, 404)
    submit({"dataset": dataset, "options": {"capital": 0}}, fresh_key, 422)
    assert submit(payload, fresh_key)["id"] != run_id
    assert submit(payload, None)["id"] != submit(payload, None)["id"]


def verify_frozen_defaults(dataset):
    from pydantic import create_model

    from api import BUILD, Options, Submission, app, submit
    from shared import project_quotas

    app.state.build = BUILD
    app.state.project_quotas = project_quotas(False)
    def direct_submit(submission, idempotency_key=None):
        req = ASGIRequest({"type": "http"})
        result = submit(req, submission, LOCAL_PROJECT_ID, idempotency_key)
        assert req.state.run_id == result["id"]
        return result

    key = uuid4().hex
    original = direct_submit(Submission(dataset=dataset), [key])
    changed = create_model("ChangedDefaults", __base__=Options, capital=(float, 5000.0))
    new_submission = Submission(dataset=dataset, options=changed())
    assert direct_submit(new_submission, [key])["id"] == original["id"]
    new_run = direct_submit(new_submission)
    original_url = f"/v1/runs/{original['id']}"
    repeated = json.loads(request(original_url + "/repeat", b"", expected_status=202))
    results = []
    for job in (original, repeated, new_run):
        for _ in range(120):
            status = json.loads(request(f"/v1/runs/{job['id']}"))
            if status["state"] in ("succeeded", "failed"):
                break
            time.sleep(0.5)
        assert status["state"] == "succeeded", status
        results.append(status)
    first, replay, fresh = results
    assert first["resolved_spec"] == replay["resolved_spec"]
    assert first["options"]["capital"] == 10000 and fresh["options"]["capital"] == 5000
    assert first["resolved_spec"]["manifest"]["spec"] != fresh["resolved_spec"]["manifest"]["spec"]
    for name, url in first["artifacts"].items():
        assert request(url) == request(replay["artifacts"][name]), name
    with connect() as db:
        db.execute("UPDATE qbt_runs SET build = 'unavailable' WHERE id = %s", (new_run["id"],))
    request(f"/v1/runs/{new_run['id']}/repeat", b"", expected_status=409)


def verify_windows(dataset):
    config = {"train_months": 1, "test_months": 2, "step_months": 1}
    verify_window_parity(dataset, config, {"strategy": "MomentumSMA"}, ["--strategy", "MomentumSMA"], 4)

    options = {"strategy": "DCA", "dca_interval": 1, "order_amount": 10, "capital": 1800,
               "daily_limit": 10, "min_notional": 1, "limit_includes_fees": True,
               "fee": 0.01, "slippage": 0.002, "risk_free": 0.02}
    flags = ["--strategy", "DCA", "--dca-interval", "1", "--order-amount", "10", "--capital", "1800",
             "--daily-limit", "10", "--min-notional", "1", "--limit-includes-fees",
             "--fee", "0.01", "--slippage", "0.002", "--risk-free", "0.02"]
    verify_window_parity(dataset, {**config, "test_months": 1}, options, flags, 5)

    for change in ({"step_months": 0}, {"train_months": 6}, {"test_months": -1}):
        payload = {"dataset": dataset, "windows": {**config, **change}}
        request("/v1/runs", json.dumps(payload).encode(), expected_status=422)


def verify_window_parity(dataset, config, options, flags, count):
    source = Path("data/sample_btc_1h.csv")
    status = run(dataset, "succeeded", options, windows=config)
    manifest = status["resolved_spec"]["manifest"]
    assert manifest["windows"] == config
    assert set(status["artifacts"]) == {"manifest.json", "summary.json", "report.html"}
    summary_bytes = request(status["artifacts"]["summary.json"])
    summary = json.loads(summary_bytes)
    windows = summary["windows"]
    assert summary["config"] == config and len(windows) == count
    assert summary["spec"] == manifest["spec"]
    currency = manifest["dataset_metadata"]["quote_currency"]
    assert summary["quote_currency"] == currency
    assert isclose(summary["mean_return"], sum(w["total_return"] for w in windows) / len(windows), abs_tol=1e-12)
    if options.get("daily_limit") is not None:
        assert summary["spec"]["strategies"] == [{"DCA": {"interval_hours": 1, "amount": 10}}]
        assert summary["spec"]["config"] == {"initial_capital": 1800, "trading_fee": 0.01,
                                             "slippage": 0.002, "risk_free_rate": 0.02}
        assert summary["spec"]["budget"] == {"daily_limit": 10, "min_notional": 1,
                                             "include_fees": True, "entry_amount": 10}
    with tempfile.TemporaryDirectory() as directory:
        tmp = Path(directory)
        output = ["--output", str(tmp / "report.html"), "--summary", str(tmp / "summary.json")]
        subprocess.run([BINARY, "walk-forward", "--input", str(source), *flags,
                        "--quote-currency", currency,
                        "--train", str(config["train_months"]), "--test", str(config["test_months"]),
                        "--step", str(config["step_months"]), *output], check=True)
        assert (tmp / "summary.json").read_bytes() == summary_bytes
        assert (tmp / "report.html").read_bytes() == request(status["artifacts"]["report.html"])
        lines = source.read_text().splitlines()
        for i, window in enumerate(windows):
            start = (config["train_months"] + i * config["step_months"]) * 720
            bars = lines[start + 1:start + 1 + config["test_months"] * 720]
            assert window["bounds"]["test_start"] == bars[0].split(",")[0]
            assert window["bounds"]["test_last"] == bars[-1].split(",")[0]
            # Indicator strategies warm up on train bars, so only DCA matches a standalone test-slice run.
            if options["strategy"] != "DCA":
                continue
            sliced = tmp / "slice.csv"
            sliced.write_text("\n".join([lines[0], *bars]) + "\n")
            ledger = tmp / "orders.csv"
            subprocess.run([BINARY, "run", "--input", str(sliced), *flags, *output,
                            "--ledger", str(ledger)], check=True)
            reference = json.loads((tmp / "summary.json").read_bytes())["portfolios"][0]
            for field in ("initial_capital", "final_equity", "total_return", "max_drawdown", "completed_trades"):
                assert window[field] == reference[field], (i, field)
            if options.get("daily_limit") is not None:
                assert window["initial_capital"] == 1800
                verify_daily_cap(ledger, config["test_months"] * 30)


def verify_daily_cap(ledger, days):
    spending = defaultdict(float)
    with ledger.open() as stream:
        orders = list(csv.DictReader(stream))
    assert any(order["status"] == "daily_limit" for order in orders)
    for order in orders:
        if order["side"] == "buy" and order["status"] == "filled":
            day = datetime.fromisoformat(order["execution_time"]).date()
            spending[day] += float(order["price"]) * float(order["quantity"]) + float(order["fee"])
    assert len(spending) == days
    assert all(isclose(value, 10, abs_tol=1e-12) for value in spending.values())


def upload(content, content_type="text/csv", *, query="", expected=201):
    return json.loads(request("/v1/datasets" + query, content, content_type, expected_status=expected))


def verify_four_hour_dataset():
    rows = ["timestamp,open,high,low,close,volume"]
    for index in range(12):
        rows.append(f"2024-01-{1 + index // 6:02d}T{index % 6 * 4:02d}:00:00Z,40,40,40,40,1")
    dataset = upload(("\n".join(rows) + "\n").encode())
    assert dataset["timeframe"] == "4h" and dataset["row_count"] == 12
    options = {"strategy": "DCA"}
    result = run(dataset["id"], "succeeded", options)
    manifest = json.loads(request(result["artifacts"]["manifest.json"]))
    assert manifest["spec"]["config"]["timeframe"] == "4h"
    windows = {"train_months": 1, "test_months": 1, "step_months": 1}
    payload = json.dumps({"dataset": dataset["id"], "options": options, "windows": windows}).encode()
    error = json.loads(request("/v1/runs", payload, expected_status=422))
    assert "requires at least 360 4h bars" in error["detail"]


def check_invalid_datasets():
    header = b"timestamp,open,high,low,close,volume\n"
    first = b"2024-01-01T00:00:00Z,40,40,40,40,1\n"
    second = b"2024-01-01T01:00:00Z,50,55,50,55,1\n"
    cases = [
        (header, "text/csv", "no bars"),
        (b"not,a,dataset\n1,2,3\n", "text/csv", "Missing timestamp"),
        (header.replace(b"timestamp", b"Date") + first, "text/csv",
         "Missing timestamp column. Use these exact lowercase column names: timestamp,open,high,low,close,volume"),
        (header + first + first, "text/csv", "Bar 2: duplicate timestamp"),
        (header + second + first, "text/csv", "Bar 2: timestamp"),
        (header + first + second.replace(b"T01:", b"T02:"), "text/csv", "Bar 2: expected consecutive hourly bars"),
        (header + first + second.replace(b"01:00:00Z", b"01:00:00.000000001Z"),
         "text/csv", "Bar 2: expected consecutive hourly bars"),
        (header + first.replace(b"2024-01-01T00:00:00Z", b"invalid"), "text/csv",
         "Bar 1: invalid timestamp. Use an ISO 8601 timestamp, for example 2024-01-01T00:00:00Z"),
        (header + first.replace(b",40,40,40,40,", b",0,40,40,40,"),
         "text/csv", "Bar 1: open must be finite and positive"),
        (header + first.replace(b",40,40,40,40,", b",NaN,40,40,40,"),
         "text/csv", "Bar 1: open must be finite and positive"),
        (header + first.replace(b",40,40,40,40,", b",oops,40,40,40,"), "text/csv", "Bar 1: open must be numeric"),
        (header + first.replace(b",1\n", b",-1\n"), "text/csv", "Bar 1: volume must be finite and nonnegative"),
        (header + first.replace(b",1\n", b",\n"), "text/csv", "Bar 1: missing volume"),
        ((FIXTURES / "invalid_ohlc.csv").read_bytes(), "text/csv", "Bar 2: low and high must bound open and close"),
        ((FIXTURES / "invalid_ohlc.parquet").read_bytes(), PARQUET, "Bar 2: low and high must bound open and close"),
        (b"not a Parquet file", PARQUET, "Export the data as a Parquet file"),
    ]
    for data, media_type, diagnostic in cases:
        error = upload(data, media_type, expected=422)
        assert diagnostic in error["detail"], (diagnostic, error)
        dataset = hashlib.sha256(data).hexdigest()
        unknown = json.loads(request(f"/v1/datasets/{dataset}", expected_status=404))
        assert unknown["detail"] == "Unknown dataset"


def rejected(req, status):
    try:
        urlopen(req, timeout=10)
    except HTTPError as exc:
        assert exc.code == status, (exc.code, status)
        return
    raise AssertionError(f"Expected HTTP {status}")


def verify_local_guards(dataset):
    body = json.dumps({"dataset": dataset}).encode()
    json_headers = {"Content-Type": "application/json"}
    rejected(Request(BASE + "/v1/runs/validate", data=body, headers=json_headers), 403)
    rejected(Request(BASE + "/v1/runs/validate", data=body,
                     headers={**json_headers, "X-QBT-Request": "1", "Host": "evil.test"}), 400)
    rejected(Request(BASE + "/healthz", headers={"Host": "evil.test:8765"}), 400)
    rejected(Request(BASE + "/metrics", headers={"Host": "evil.test:8765"}), 400)
    with urlopen(BASE + "/", timeout=10) as response:
        assert response.headers["Content-Security-Policy"] == "default-src 'self'; frame-ancestors 'none'"
        assert response.headers["Referrer-Policy"] == "no-referrer"


def verify_strategy_schema():
    catalog = json.loads(subprocess.check_output([BINARY, "strategies", "--json"]))
    schema = json.loads(request("/v1/run-options"))
    assert schema["strategy_catalog"] == catalog
    assert schema["strategy_catalog"]["rule_document"]["schema"] == "qbt.rule/1"
    assert schema["properties"]["strategy"]["enum"] == [
        *(strategy["id"] for strategy in catalog["strategies"]), catalog["user_rule_id"], catalog["comparison_id"]
    ]
    assert schema["properties"]["strategy"]["default"] == catalog["default_strategy"]
    assert all(strategy["tunable_parameters"] for strategy in catalog["strategies"])
    assert all(
        parameter["id"] and parameter["type"] in ("integer", "number", "enum")
        and parameter["description"]
        for strategy in catalog["strategies"]
        for parameter in strategy["tunable_parameters"]
    )
    for parameter in catalog["parameters"]:
        field = schema["properties"][parameter["id"]]
        assert field["default"] == parameter["default"]
        value = next(item for item in field["anyOf"] if item["type"] != "null") if "anyOf" in field else field
        assert value["type"] == parameter["type"]
        for bound, key in (
            ("minimum", "minimum"), ("maximum", "maximum"),
            ("exclusive_minimum", "exclusiveMinimum"), ("exclusive_maximum", "exclusiveMaximum"),
        ):
            assert value.get(key) == parameter.get(bound)


def verify_strategy_params(dataset):
    params = {"lookback": 30, "buy_threshold": 0.02, "sell_threshold": 0.015}
    result = run(dataset, "succeeded", {"strategy": "MomentumSMA", "params": params})
    manifest = json.loads(request(result["artifacts"]["manifest.json"]))
    assert manifest["spec"]["strategies"] == [{"MomentumSMA": {
        "lookback": 30, "buy_threshold": 0.02, "sell_threshold": 0.015,
    }}]
    with connect() as db:
        queued_before = db.execute("SELECT count(*) AS count FROM qbt_runs").fetchone()["count"]
    invalid_cases = (
        ("MomentumSMA", {"nope": 1}),
        ("MomentumSMA", {"lookback": 0}),
        ("MomentumSMA", {"lookback": 1.5}),
        ("RegimeSwitch", {"buy_regime": "Unknown"}),
    )
    for strategy, invalid in invalid_cases:
        request("/v1/runs", json.dumps({
            "dataset": dataset,
            "options": {"strategy": strategy, "params": invalid},
        }).encode(), expected_status=422)
    with connect() as db:
        queued_after = db.execute("SELECT count(*) AS count FROM qbt_runs").fetchone()["count"]
    assert queued_after == queued_before


def verify_rule_documents(dataset):
    root = Path(__file__).resolve().parents[2]
    document = json.loads((root / "examples/rules/sma-cross.json").read_bytes())
    validation = json.loads(request("/v1/rules/validate", json.dumps(document).encode(), expected_status=200))
    assert validation["valid"] is True and validation["warm_up"] == 20

    invalid = json.loads(json.dumps(document))
    invalid["entry"]["when"]["left"] = {
        "op": "gt", "left": {"op": "const", "value": 1}, "right": {"op": "const", "value": 2},
    }
    invalid_result = json.loads(request("/v1/rules/validate", json.dumps(invalid).encode(), expected_status=200))
    assert invalid_result["valid"] is False
    assert invalid_result["errors"][0]["path"] == "entry.when.left"

    oversized = {"schema": "qbt.rule/1", "padding": "x" * (64 * 1024)}
    request("/v1/rules/validate", json.dumps(oversized).encode(), expected_status=413)
    oversized_unknown_schema = {**oversized, "schema": "qbt.rule/2"}
    request("/v1/rules/validate", json.dumps(oversized_unknown_schema).encode(), expected_status=413)
    for schema_case in ({k: v for k, v in document.items() if k != "schema"}, {**document, "schema": "qbt.rule/2"}):
        schema_result = json.loads(
            request("/v1/rules/validate", json.dumps(schema_case).encode(), expected_status=200)
        )
        assert schema_result["valid"] is False and schema_result["warm_up"] is None
        assert schema_result["errors"][0]["path"] == "schema"

    with connect() as db:
        before = db.execute("SELECT count(*) AS count FROM qbt_runs").fetchone()["count"]
    payload = {
        "dataset": dataset,
        "options": {"strategy": "UserRule", "rule": invalid, "capital": 1800},
    }
    request("/v1/runs", json.dumps(payload).encode(), expected_status=422)
    error = json.loads(request("/v1/runs/validate", json.dumps(payload).encode(), expected_status=422))
    assert error["detail"][0]["loc"] == ["body", "options", "rule", "entry", "when", "left"]
    with connect() as db:
        after = db.execute("SELECT count(*) AS count FROM qbt_runs").fetchone()["count"]
    assert after == before

    options = {"strategy": "UserRule", "rule": document, "capital": 1800}
    first = run(dataset, "succeeded", options)
    first_ledger = request(first["artifacts"]["orders.csv"])
    repeated = json.loads(request(f"/v1/runs/{first['id']}/repeat", b"", expected_status=202))
    for _ in range(120):
        repeated_status = json.loads(request(f"/v1/runs/{repeated['id']}"))
        if repeated_status["state"] in ("failed", "succeeded"):
            break
        time.sleep(0.5)
    assert repeated_status["state"] == "succeeded", repeated_status
    assert request(repeated_status["artifacts"]["orders.csv"]) == first_ledger

    with tempfile.TemporaryDirectory() as directory:
        local_ledger = Path(directory) / "orders.csv"
        # Keep the CLI's HTML side output alongside the scratch ledger, not in the checkout.
        subprocess.run([
            BINARY, "run", "--strategy", "@" + str(root / "examples/rules/sma-cross.json"),
            "--input", str(root / "data/sample_btc_1h.csv"), "--capital", "1800", "--ledger", str(local_ledger),
            "--output", str(Path(directory) / "report.html"),
        ], check=True)
        assert first_ledger == local_ledger.read_bytes()


def metrics_samples():
    with urlopen(BASE + "/metrics", timeout=10) as response:
        assert response.headers["Content-Type"].startswith("text/plain")
        assert response.headers["Cache-Control"] == "private, no-store"
        content = response.read().decode()
    return {(sample.name, tuple(sorted(sample.labels.items()))): sample.value
            for metric in text_string_to_metric_families(content) for sample in metric.samples}


def verify_observability(run_id):
    client_id = "http-smoke-test"
    for supplied, expected in ((client_id, client_id), ("abc def", None), ("a" * 129, None)):
        req = Request(f"{BASE}/v1/runs/{run_id}?diagnostic=not-a-label", headers={"X-Request-ID": supplied})
        with urlopen(req, timeout=10) as response:
            echoed = response.headers["X-Request-ID"]
            if expected:
                assert echoed == expected
            else:
                assert len(echoed) == 32 and int(echoed, 16)
    with urlopen(BASE + "/readyz", timeout=10) as response:
        assert response.status == 200 and json.load(response) == {"status": "ready"}
        assert len(response.headers["X-Request-ID"]) == 32
    assert request("/unmatched-probe", expected_status=404)
    samples = metrics_samples()
    assert samples["qbt_runs", (("state", "succeeded"),)] > 0
    assert samples["qbt_run_duration_seconds", (("state", "succeeded"),)] >= 0
    assert samples["qbt_queue_oldest_seconds", ()] >= 0
    assert samples["qbt_http_request_seconds_count", ()] > 0
    run_route = (("method", "GET"), ("route", "/v1/runs/{run_id}"), ("status", "200"))
    assert samples["qbt_http_requests_total", run_route] > 0
    assert samples["qbt_http_requests_total", (("method", "GET"), ("route", "unmatched"), ("status", "404"))] > 0
    assert all(run_id not in str(labels) and client_id not in str(labels) and "not-a-label" not in str(labels)
               for _, labels in samples)


def main():
    for attempt in range(40):
        try:
            request("/openapi.json")
            break
        except OSError:
            if attempt == 39:
                raise
            time.sleep(0.5)
    verify_strategy_schema()
    verify_four_hour_dataset()
    options = {"strategy": "all", "capital": 1800, "daily_limit": 10, "order_amount": 10, "min_notional": 1}
    content = Path("data/sample_btc_1h.csv").read_bytes()
    sample = upload(content, query="?symbol=BTC&quote_currency=USD")
    assert sample == {
        "id": hashlib.sha256(content).hexdigest(),
        "format": "csv",
        "symbol": "BTC",
        "quote_currency": "USD",
        "source": None,
        "schema_version": 1,
        "timeframe": "1h",
        "row_count": 4320,
        "start": "2024-01-01T00:00:00Z",
        "end": "2024-06-28T23:00:00Z",
    }
    assert upload(content) == sample
    assert upload(content, query="?symbol=ETH", expected=409)["detail"].startswith("Conflicting metadata")
    assert json.loads(request(f"/v1/datasets/{sample['id']}")) == sample
    assert json.loads(request("/v1/datasets"))["datasets"].count(sample) == 1
    snapshot = verify_run_validation(sample["id"], options)
    status = run(sample["id"], "succeeded", options)
    verify_observability(status["id"])
    assert status["resolved_spec"] == snapshot
    assert status["symbol"] == "BTC" and status["quote_currency"] == "USD"
    files = status["artifacts"]
    with urlopen(BASE + files["orders.csv"], timeout=10) as response:
        assert response.headers["X-Content-Type-Options"] == "nosniff"
    reference_ledger, reference_report = sample_comparison_artifacts()
    assert request(files["orders.csv"]) == reference_ledger
    assert request(files["report.html"]) == reference_report
    assert json.loads(request(files["manifest.json"]))["spec"]["include_benchmarks"]
    summary = json.loads(request(files["summary.json"]))
    equity = json.loads(request(files["equity.json"]))
    assert summary["version"] == equity["version"] == 1
    assert summary["symbol"] == "BTC" and summary["quote_currency"] == "USD"
    portfolios = {r["name"]: r for r in summary["portfolios"]}
    assert set(portfolios) == {"DCA", "DipDCA", "VolAdjustedDCA", "MomentumSMA", "RegimeSwitch", "Cash", "Buy and hold"}
    assert round(portfolios["DCA"]["final_equity"], 2) == 1875.49
    dip = portfolios["DipDCA"]
    assert round(dip["final_equity"], 2) == 1862.67
    assert round(dip["difference_vs_dca"], 2) == -12.82
    assert round(dip["unspent_reserve"], 2) == 879.08 and dip["max_reserve_wait_hours"] == 386
    source = Path("data/sample_btc_1h.csv")
    with source.open() as stream:
        times = [datetime.fromisoformat(row["timestamp"]) for row in csv.DictReader(stream)]
    assert [datetime.fromisoformat(t) for t in equity["timestamps"]] == times
    assert {p["name"] for p in equity["portfolios"]} == set(portfolios)
    for curve in equity["portfolios"]:
        assert len(curve["values"]) == len(times)
        assert curve["values"][0] == 1800
        assert curve["values"][-1] == portfolios[curve["name"]]["final_equity"]
    with tempfile.TemporaryDirectory() as directory:
        tmp = Path(directory)
        (tmp / "manifest.json").write_bytes(request(files["manifest.json"]))
        subprocess.run([BINARY, "replay",
                        "--manifest", str(tmp / "manifest.json"), "--input", str(source),
                        "--output", str(tmp / "report.html"), "--summary", str(tmp / "summary.json"),
                        "--equity", str(tmp / "equity.json")], check=True)
        for name in ("summary.json", "equity.json"):
            assert request(files[name]) == (tmp / name).read_bytes()
    alias = run(sample["id"], "succeeded", {"strategy": "voldca", "order_amount": 24})
    assert alias["options"]["strategy"] == "VolAdjustedDCA"
    spec = json.loads(request(alias["artifacts"]["manifest.json"]))["spec"]
    assert spec["strategies"][0]["VolAdjustedDCA"]["base_amount"] == 1

    check_invalid_datasets()
    verify_local_guards(sample["id"])

    # The equivalent fixtures have matching coverage and results and distinct content IDs.
    csv_data = (FIXTURES / "hourly.csv").read_bytes()
    csv_id = hashlib.sha256(csv_data).hexdigest()
    with connect() as db:
        inserted = db.execute("""
            INSERT INTO qbt_datasets (project_id, id, csv) VALUES (%s, %s, %s) ON CONFLICT DO NOTHING RETURNING id
        """, (LOCAL_PROJECT_ID, csv_id, csv_data)).fetchone()
    if inserted:
        assert json.loads(request(f"/v1/datasets/{csv_id}"))["schema_version"] is None
    parquet_input = FIXTURES / "hourly.parquet"
    parquet = upload(parquet_input.read_bytes(), PARQUET)
    assert parquet["format"] == "parquet" and parquet["row_count"] == 2
    assert parquet["start"] == "2024-01-01T00:00:00Z" and parquet["end"] == "2024-01-01T01:00:00Z"
    assert parquet["id"] == hashlib.sha256(parquet_input.read_bytes()).hexdigest() != csv_id
    reference_options = {"strategy": "DCA", "capital": 1000, "dca_interval": 1, "fee": 0.01, "slippage": 0}
    csv_run = run(csv_id, "succeeded", reference_options)
    csv_metadata = upload(csv_data)
    assert csv_metadata["id"] == csv_id and csv_metadata["format"] == "csv"
    for field in ("schema_version", "timeframe", "row_count", "start", "end"):
        assert csv_metadata[field] == parquet[field]
    parquet_run = run(parquet["id"], "succeeded", reference_options)
    assert json.loads(request(parquet_run["artifacts"]["summary.json"]))["portfolios"][0]["final_equity"] == 1009
    for name, url in parquet_run["artifacts"].items():
        assert request(url) == request(csv_run["artifacts"][name]), name
    with tempfile.TemporaryDirectory() as directory:
        tmp = Path(directory)
        (tmp / "manifest.json").write_bytes(request(parquet_run["artifacts"]["manifest.json"]))
        subprocess.run([BINARY, "replay",
                        "--manifest", str(tmp / "manifest.json"), "--input", str(parquet_input),
                        "--output", str(tmp / "report.html")], check=True)
        assert request(parquet_run["artifacts"]["report.html"]) == (tmp / "report.html").read_bytes()

    # Invalid legacy bytes stay addressable. The worker still reports an error for them.
    legacy = b"old,bad,dataset\n1,2,3\n"
    legacy_id = hashlib.sha256(legacy).hexdigest()
    with connect() as db:
        db.execute(
            "INSERT INTO qbt_datasets (project_id, id, csv) VALUES (%s, %s, %s) ON CONFLICT DO NOTHING",
            (LOCAL_PROJECT_ID, legacy_id, legacy),
        )
    assert json.loads(request(f"/v1/datasets/{legacy_id}"))["schema_version"] is None
    failed = run(legacy_id, "failed", {})
    assert failed["error"] and not failed["artifacts"]
    failure_class = failed["error_class"]
    assert metrics_samples()["qbt_run_failures", (("error_class", failure_class),)] > 0
    try:
        request(f"/v1/runs/{failed['id']}/artifacts/report.html")
    except HTTPError as exc:
        assert exc.code == 404
    else:
        raise AssertionError("Published a failed run")

    request(f"/v1/runs/{failed['id']}/repeat", b"", expected_status=409)
    verify_idempotency()
    verify_strategy_params(sample["id"])
    verify_rule_documents(sample["id"])
    verify_frozen_defaults(sample["id"])
    verify_windows(sample["id"])


def test_readiness_rejects_build_and_schema_mismatches(monkeypatch):
    import api

    with scratch_database():
        monkeypatch.setenv("QBT_ALLOWED_HOSTS", "testserver")
        with TestClient(api.app) as client:
            assert client.get("/readyz").status_code == 200
            with monkeypatch.context() as patch:
                patch.setattr(api, "build_id", lambda: "different")
                assert client.get("/readyz").status_code == 503
                assert client.get("/healthz").status_code == 200

            unknown = MIGRATIONS[-1][0] + 1
            with connect() as db:
                db.execute("INSERT INTO qbt_schema_migrations (version, name) VALUES (%s, 'future')", (unknown,))
            assert client.get("/readyz").status_code == 503
            assert client.get("/healthz").status_code == 200
            with connect() as db:
                db.execute("DELETE FROM qbt_schema_migrations WHERE version = %s", (unknown,))
                db.execute("DELETE FROM qbt_schema_migrations WHERE version = %s", (MIGRATIONS[-1][0],))
            assert client.get("/readyz").status_code == 503
            assert client.get("/healthz").status_code == 200


def test_json_log_format():
    record = logging.makeLogRecord({
        "name": "qbt.api", "levelname": "INFO", "msg": "request", "request_id": "test-id",
        "run_id": uuid4(), "method": "POST", "route": "/v1/runs", "status": 202, "duration_seconds": 0.01,
    })
    result = json.loads(JsonLogFormatter().format(record))
    assert datetime.fromisoformat(result.pop("ts")).utcoffset().total_seconds() == 0
    assert result == {
        "logger": "qbt.api", "level": "INFO", "msg": "request", "request_id": "test-id",
        "run_id": str(record.run_id), "method": "POST", "route": "/v1/runs", "status": 202, "duration_seconds": 0.01,
    }


def test_platform_http(platform_services):
    main()


if __name__ == "__main__":
    main()
