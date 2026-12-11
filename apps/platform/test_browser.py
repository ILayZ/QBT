"""Exercise the local workspace against the running API and worker in CI."""
import csv
import hashlib
import json
import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import expect, sync_playwright

from parity_test_support import sample_comparison_artifacts
from shared import BINARY, LOCAL_PROJECT_ID, connect

pytestmark = [pytest.mark.db, pytest.mark.browser]


def verify_strategy_fields(page):
    catalog = page.request.get("http://127.0.0.1:8765/v1/run-options").json()["strategy_catalog"]
    strategy = page.get_by_label("Strategy", exact=True)
    expect(strategy).to_have_value(catalog["default_strategy"])
    assert strategy.locator("option").evaluate_all("(options) => options.map(option => option.value)") == [
        *(item["id"] for item in catalog["strategies"]), catalog["user_rule_id"],
        "rule-document", catalog["comparison_id"]
    ]
    page.get_by_text("Execution and strategy settings", exact=True).click()
    selected = {item["id"]: set(item["parameter_ids"]) for item in catalog["strategies"]}
    selected[catalog["comparison_id"]] = {item["id"] for item in catalog["parameters"]}
    for choice, applicable in selected.items():
        strategy.select_option(choice)
        for parameter in catalog["parameters"]:
            field = page.locator(f'input[name="{parameter["id"]}"]')
            if parameter["id"] in applicable:
                expect(field).to_be_visible()
                expect(field).to_be_enabled()
                default = parameter["default"]
                if default is not None:
                    assert field.evaluate("(input) => input.valueAsNumber") == default
            else:
                expect(field).to_be_hidden()
                expect(field).to_be_disabled()
    for item in catalog["strategies"]:
        for fixed in item["fixed_parameters"]:
            expect(page.locator(f'input[name="{fixed["id"]}"]')).to_have_count(0)
    strategy.select_option("DipDCA")
    dip = page.get_by_label("DipDCA lookback (hours)")
    dip.fill("72")
    strategy.select_option("MomentumSMA")
    expect(dip).to_be_disabled()
    strategy.select_option("DipDCA")
    expect(dip).to_have_value("72")
    dip.fill("168")
    page.get_by_text("Execution and strategy settings", exact=True).click()


def submit_with_delayed_upload(page):
    start = page.get_by_role("button", name="Start backtest")
    evaluation = page.get_by_label("Evaluation", exact=True)
    strategy = page.get_by_label("Strategy", exact=True)
    file = page.get_by_label("Market data")
    progress = page.locator("#submission-progress")
    upload_url = "**/v1/datasets?*"
    uploads = []

    def hold_upload(route):
        uploads.append(route)

    page.route(upload_url, hold_upload)
    page.get_by_text("Upload metadata", exact=True).click()
    symbol = page.get_by_label("Symbol")
    quote = page.get_by_label("Quote currency")
    symbol.fill(" BTC ")
    quote.fill(" USD ")

    def is_upload(request):
        return request.method == "POST" and urlsplit(request.url).path == "/v1/datasets"

    with page.expect_request(is_upload):
        start.click()
    expect(progress).to_have_text("Uploading dataset…")
    expect(progress).to_be_visible()
    for control in (start, evaluation, strategy, file, symbol, quote):
        expect(control).to_be_disabled()

    uploads.pop().fulfill(status=503, json={"detail": "Upload temporarily unavailable"})
    expect(page.locator("#error")).to_have_text("Upload temporarily unavailable")
    expect(progress).to_be_empty()
    expect(start).to_be_enabled()
    expect(evaluation).to_have_value("standard")
    expect(strategy).to_have_value("all")
    expect(symbol).to_have_value(" BTC ")
    expect(quote).to_have_value(" USD ")
    assert file.evaluate("input => input.files[0].name") == "sample_btc_1h.csv"

    with page.expect_request(is_upload) as uploaded:
        start.click()
    expect(progress).to_have_text("Uploading dataset…")
    assert parse_qs(urlsplit(uploaded.value.url).query) == {"symbol": ["BTC"], "quote_currency": ["USD"]}
    content = Path("data/sample_btc_1h.csv").read_bytes()
    assert uploaded.value.post_data_buffer == content

    # Scripted changes bypass the disabled controls and must still leave the payload frozen.
    evaluation.evaluate("""select => {
        select.value = "windows";
        select.dispatchEvent(new Event("change"));
    }""")
    expect(strategy).to_have_value("DCA")
    with page.expect_response(lambda response: response.request.method == "POST"
                              and urlsplit(response.url).path == "/v1/runs") as received:
        uploads.pop().continue_()
    page.unroute(upload_url)
    response = received.value
    assert response.status == 202, response.text()
    payload = response.request.post_data_json
    assert payload["dataset"] == hashlib.sha256(content).hexdigest()
    assert "windows" not in payload
    expected_options = {"strategy": "all", "capital": 1800, "order_amount": 10, "daily_limit": 10,
                        "min_notional": 1, "limit_includes_fees": False}
    for name, value in expected_options.items():
        assert payload["options"][name] == value

    expect(page.get_by_role("status")).to_have_text("succeeded", timeout=90000)
    saved = page.request.get("http://127.0.0.1:8765/v1/runs/" + response.json()["id"]).json()
    assert saved["dataset"] == payload["dataset"]
    assert saved["options"].get("windows") is None
    assert saved["symbol"] == "BTC" and saved["quote_currency"] == "USD"
    for name, value in payload["options"].items():
        assert saved["options"][name] == value
    expect(progress).to_be_empty()
    expect(evaluation).to_be_enabled()


def verify_dataset_validation(page):
    page.goto("http://127.0.0.1:8765")
    chooser = page.get_by_label("Market data")
    picker = page.get_by_label("Saved dataset")
    validate = page.get_by_role("button", name="Validate and save dataset")
    message = page.locator("#validation-message")
    coverage = page.locator("#dataset-note")
    start = page.get_by_role("button", name="Start backtest")
    run_requests = []
    page.on("request", lambda request: run_requests.append(request)
            if request.method == "POST" and urlsplit(request.url).path == "/v1/runs" else None)

    with page.expect_download() as downloaded:
        page.get_by_role("link", name="Download sample CSV").click()
    sample = Path(downloaded.value.path()).read_bytes()
    expect(validate).to_be_disabled()
    chooser.set_input_files({"name": "dataset.xlsx", "mimeType": "application/octet-stream", "buffer": b"example"})
    validate.click()
    expect(message).to_contain_text("Export your data as a .csv or .parquet file")
    chooser.set_input_files({"name": "bad-header.csv", "mimeType": "text/csv",
                             "buffer": sample.replace(b"timestamp", b"Date", 1)})
    validate.click()
    expect(message).to_contain_text("Missing timestamp column. Use these exact lowercase column names")
    expect(picker).to_have_value("")

    page.get_by_label("Evaluation", exact=True).select_option("windows")
    page.get_by_text("Upload metadata", exact=True).click()

    def validate_csv(name, content):
        chooser.set_input_files({"name": name, "mimeType": "text/csv", "buffer": content})
        page.get_by_label("Symbol").fill("ISSUE42")
        page.get_by_label("Quote currency").fill("EUR")
        validate.click()
        expect(message).to_have_text("Dataset validated and saved.")
        dataset_id = hashlib.sha256(content).hexdigest()
        expect(picker).to_have_value(dataset_id)
        expect(page.locator("#dataset-id")).to_have_text(dataset_id)
        return dataset_id

    short_id = validate_csv("sample-hourly.csv", sample)
    expect(coverage).to_contain_text("3 hourly bars · 2024-01-01T00:00:00Z to 2024-01-01T02:00:00Z (UTC)")
    expect(coverage).to_contain_text("Walk-forward requires at least 1,440 hourly bars")
    start.click()
    expect(picker).to_be_focused()
    expect(coverage).to_contain_text("Choose a longer dataset or shorten")

    begin = datetime(2024, 1, 1, 2, tzinfo=timezone(timedelta(hours=2)))
    rows = [f"{(begin + timedelta(hours=hour)).isoformat()},40,40,40,40,1\n" for hour in range(1440)]
    longer = sample.splitlines(keepends=True)[0] + "".join(rows).encode()
    long_id = validate_csv("two-months.csv", longer)
    versions = picker.locator("option").filter(has_text="ISSUE42 / EUR")
    expect(versions).to_have_count(2)
    expect(versions.filter(has_text="3 hourly bars")).to_have_attribute("value", short_id)
    expect(versions.filter(has_text="1,440 hourly bars")).to_have_attribute("value", long_id)
    expect(coverage).to_contain_text("2024-01-01T00:00:00Z to 2024-02-29T23:00:00Z (UTC)")
    expect(coverage).to_contain_text("Fits the selected walk-forward settings")
    page.get_by_label("Test length").fill("2")
    expect(coverage).to_contain_text("Walk-forward requires at least 2,160 hourly bars")
    page.get_by_label("Evaluation", exact=True).select_option("standard")
    expect(coverage).to_contain_text("Fits full dataset evaluation")
    assert not run_requests


def verify_rule_workflow(page):
    base = "http://127.0.0.1:8765"
    page.goto(base)
    page.get_by_label("Market data").set_input_files("data/bar-rule-hourly.csv")
    page.get_by_label("Strategy", exact=True).select_option("UserRule")

    def run(button):
        with page.expect_response(lambda r: r.request.method == "POST" and r.status == 202) as submitted:
            page.get_by_role("button", name=button, exact=True).click()
        run_id = submitted.value.json()["id"]
        expect(page).to_have_url(base + "/?run=" + run_id)
        expect(page.get_by_role("status")).to_have_text("succeeded", timeout=90000)
        return page.request.get(base + "/v1/runs/" + run_id).json()

    original = run("Start backtest")
    definition = {"name": "CloseAboveOpen", "revision": 1, "buy_when": "close_above_open", "amount": 100}
    assert original["resolved_spec"]["manifest"]["spec"]["strategies"] == [{"BarRuleV1": definition}]
    page.get_by_role("button", name="Edit a copy").click()
    page.get_by_label("Revision", exact=True).fill("2")
    page.get_by_label("Buy amount", exact=True).fill("50")
    variant = run("Start backtest")
    assert variant["options"]["rule"] == {**definition, "revision": 2, "amount": 50}
    page.goto(base + "/?run=" + original["id"])
    repeated = run("Repeat exactly")
    assert repeated["resolved_spec"] == original["resolved_spec"]


def verify_rule_document_workflow(page):
    base = "http://127.0.0.1:8765"
    page.goto(base)
    csv_path = Path("data/sample_btc_1h.csv")
    uploaded = page.request.post(
        base + "/v1/datasets", data=csv_path.read_bytes(),
        headers={"X-QBT-Request": "1", "Content-Type": "text/csv"},
    )
    assert uploaded.status == 201, uploaded.text()
    dataset = uploaded.json()["id"]
    page.reload()
    page.locator("#dataset").select_option(dataset)
    page.get_by_label("Strategy", exact=True).select_option(label="Build a rule")
    page.get_by_label("Initial capital").fill("1800")
    editor = page.locator("#document-editor")
    start = page.get_by_role("button", name="Start backtest", exact=True)

    def node(path):
        return editor.locator(f'[data-path="{path}"]')

    def op(path, value):
        node(path + ".op").get_by_label("Operator").select_option(value)

    root = "entry.when"
    op(root, "and")
    add_condition = node(root).get_by_role("button", name="Add condition", exact=True)
    add_condition.click()
    third = node(root + ".args[2]")
    expect(third).to_be_visible()
    third.get_by_role("button", name="Remove", exact=True).click()
    expect(third).to_have_count(0)
    assert all(button.is_disabled() for button in node(root).get_by_role("button", name="Remove", exact=True).all())
    exit_rule = editor.get_by_label("Exit rule", exact=True)
    exit_rule.check()
    expect(node("exit.when")).to_be_visible()
    exit_rule.uncheck()
    expect(node("exit.when")).to_have_count(0)
    first = root + ".args[0]"
    second = root + ".args[1]"
    op(first + ".right", "indicator")
    sma = node(first + ".right")
    sma.get_by_label("Indicator", exact=True).select_option("sma")
    sma.get_by_label("Period", exact=True).fill("20")
    op(second, "lt")
    op(second + ".left", "indicator")
    rsi = node(second + ".left")
    rsi.get_by_label("Indicator", exact=True).select_option("rsi")
    rsi.get_by_label("Period", exact=True).fill("14")
    op(second + ".right", "const")
    node(second + ".right").get_by_label("Value", exact=True).fill("70")
    expect(start).to_be_enabled()

    def recent_runs():
        return page.request.get(base + "/v1/runs?limit=100").json()["runs"]

    before = len(recent_runs())
    period = sma.get_by_label("Period", exact=True)
    download = editor.get_by_role("button", name="Download rule JSON")
    period_field = node(first + ".right.spec.period")
    for value, message in [("", "Enter a number."), ("20.5", "Enter a whole number."),
                           ("0", "Enter a number of at least")]:
        period.fill(value)
        expect(start).to_be_disabled()
        expect(download).to_be_disabled()
        error = period_field.locator(".field-error")
        expect(error).to_contain_text(message)
        expect(period).to_have_attribute("aria-invalid", "true")
        expect(period).to_have_attribute("aria-describedby", error.get_attribute("id"))
        assert not error.evaluate("(error) => Boolean(error.closest('label'))")
    page.locator("form").evaluate("(form) => form.requestSubmit()")
    assert len(recent_runs()) == before
    period.fill("20")
    expect(start).to_be_enabled()
    expect(download).to_be_enabled()
    expect(period_field.locator(".field-error")).to_have_count(0)
    expect(period).not_to_have_attribute("aria-invalid", "true")

    def reject_rule(route):
        route.fulfill(status=422, json={"detail": [{
            "loc": ["body", "options", "rule", "entry", "when", "args", 0, "right", "spec", "period"],
            "msg": "Test submission validation", "type": "rule_document",
        }]})

    page.route("**/v1/runs", reject_rule)
    start.click()
    expect(sma.locator(".field-error")).to_have_text("Test submission validation")
    expect(start).to_be_disabled()
    page.unroute("**/v1/runs", reject_rule)
    sma.get_by_label("Period", exact=True).fill("21")
    sma.get_by_label("Period", exact=True).fill("20")
    expect(start).to_be_enabled()

    def switch_strategy_before_error(route):
        page.locator("#strategy").evaluate(
            """(strategy) => {
              strategy.value = "DCA";
              strategy.dispatchEvent(new Event("change"));
            }"""
        )
        reject_rule(route)

    page.route("**/v1/runs", switch_strategy_before_error)
    try:
        start.click()
        expect(page.locator("#error")).to_contain_text("Test submission validation")
        expect(editor).to_be_hidden()
        page.get_by_label("Strategy", exact=True).select_option(label="Build a rule")
        expect(start).to_be_enabled()
    finally:
        page.unroute("**/v1/runs", switch_strategy_before_error)

    def submit(button, endpoint):
        with page.expect_response(
            lambda response: urlsplit(response.url).path == endpoint and response.request.method == "POST"
        ) as received:
            page.get_by_role("button", name=button, exact=True).click()
        response = received.value
        assert response.status == 202, response.text()
        run_id = response.json()["id"]
        expect(page).to_have_url(base + "/?run=" + run_id)
        expect(page.get_by_role("status")).to_have_text("succeeded", timeout=90000)
        return page.request.get(base + "/v1/runs/" + run_id).json()

    original = submit("Start backtest", "/v1/runs")
    assert original["options"]["rule"]["revision"] == 1
    assert original["options"]["rule"]["entry"]["when"]["args"][1] == {
        "op": "lt", "left": {"op": "indicator", "spec": {"indicator": "rsi", "period": 14}, "source": "close"},
        "right": {"op": "const", "value": 70},
    }

    read_only = page.get_by_role("region", name="Rule document (read-only)")
    expect(read_only).to_be_visible()
    controls = read_only.locator("input, select, button")
    assert controls.count() > 0
    assert all(controls.nth(i).is_disabled() for i in range(controls.count()))
    assert read_only.locator("pre").count() == 0

    with TemporaryDirectory() as directory:
        path = Path(directory)
        with page.expect_download() as downloaded:
            editor.get_by_role("button", name="Download rule JSON").click()
        assert downloaded.value.suggested_filename == "CustomRule-r1.json"
        rule_path = path / downloaded.value.suggested_filename
        downloaded.value.save_as(rule_path)
        assert json.loads(rule_path.read_bytes()) == original["options"]["rule"]
        ledger = path / "orders.csv"
        subprocess.run(
            [BINARY, "run", "--strategy", "@" + str(rule_path), "--input", csv_path,
             "--capital", "1800", "--ledger", ledger, "--output", path / "report.html"],
            check=True, capture_output=True,
        )
        with page.expect_download() as downloaded_ledger:
            page.get_by_role("link", name="Download order ledger").click()
        assert Path(downloaded_ledger.value.path()).read_bytes() == ledger.read_bytes()

    page.get_by_role("button", name="Edit a copy", exact=True).click()
    revision = editor.get_by_label("Revision", exact=True)
    expect(revision).to_have_value("1")
    sma.get_by_label("Period", exact=True).fill("22")
    expect(revision).to_have_value("2")
    sma.get_by_label("Period", exact=True).fill("23")
    expect(revision).to_have_value("2")
    revised = submit("Start backtest", "/v1/runs")
    assert revised["options"]["rule"]["revision"] == 2
    assert revised["options"]["rule"]["entry"]["when"]["args"][0]["right"]["spec"]["period"] == 23
    repeated = submit("Repeat exactly", f"/v1/runs/{revised['id']}/repeat")
    assert repeated["resolved_spec"] == revised["resolved_spec"]
    assert read_only.locator("input:enabled, select:enabled, button:enabled").count() == 0

    # Without a rule catalog, preserve the saved rule as readable JSON.
    def hide_rule_catalog(route):
        response = route.fetch()
        options = response.json()
        options["strategy_catalog"].pop("rule_document")
        route.fulfill(response=response, json=options)

    page.route("**/v1/run-options", hide_rule_catalog)
    try:
        page.reload()
        expect(start).to_be_enabled()
        expect(read_only.locator("pre")).to_be_visible()
        assert json.loads(read_only.locator("pre").text_content()) == revised["options"]["rule"]
    finally:
        page.unroute("**/v1/run-options", hide_rule_catalog)

    # Incomplete saved expressions should render without discarding the source document.
    malformed = {"schema": "qbt.rule/1", "name": "Incomplete", "revision": 1,
                 "entry": {"amount": 100, "when": {"op": "and"}},
                 "exit": {"when": {"op": "gt", "left": {"op": "indicator"}}}}
    page.evaluate(
        """async (rule) => {
          const catalog = (await (await fetch("/v1/run-options")).json()).strategy_catalog.rule_document;
          const {createRuleEditor} = await import("/ui/rule-editor.js");
          const root = document.createElement("section");
          root.id = "malformed-test";
          document.querySelector("main").append(root);
          const editor = createRuleEditor(root, catalog);
          editor.load(rule);
          if (JSON.stringify(editor.document()) !== JSON.stringify(rule)) {
            throw new Error("Malformed source changed during load");
          }
        }""", malformed,
    )
    incomplete = page.locator("#malformed-test")
    expect(incomplete.get_by_role("button", name="Add condition")).to_be_enabled()
    expect(incomplete.get_by_label("Indicator", exact=True)).to_have_value("")
    expect(incomplete.get_by_text("This expression is missing or unsupported.")).to_be_visible()


def run(playwright):
    legacy = b"old,bad,dataset\n1,2,3\n"
    legacy_id = hashlib.sha256(legacy).hexdigest()
    with connect() as db:
        db.execute(
            "INSERT INTO qbt_datasets (project_id, id, csv) VALUES (%s, %s, %s) ON CONFLICT DO NOTHING",
            (LOCAL_PROJECT_ID, legacy_id, legacy),
        )

    chrome = shutil.which("google-chrome") or shutil.which("chromium")
    browser = playwright.chromium.launch(executable_path=chrome)
    page = browser.new_page(viewport={"width": 390, "height": 844}, locale="en-US")
    fixture = Path(__file__).with_name("fixtures") / "hourly.parquet"
    uploaded = page.request.post(
        "http://127.0.0.1:8765/v1/datasets", data=fixture.read_bytes(),
        headers={"Content-Type": "application/vnd.apache.parquet", "X-QBT-Request": "1"},
    )
    assert uploaded.status == 201, uploaded.text()
    page.goto("http://127.0.0.1:8765")
    verify_strategy_fields(page)
    page.get_by_label("Market data").set_input_files("data/sample_btc_1h.csv")
    page.get_by_label("Strategy", exact=True).select_option("all")
    page.get_by_label("Initial capital").fill("1800")
    page.get_by_label("Order amount").fill("10")
    page.get_by_label("Daily buy limit").fill("10")
    page.get_by_role("spinbutton", name="Minimum order", exact=True).fill("1")
    submit_with_delayed_upload(page)
    expect(page.get_by_text("Attempt 1 · Artifacts published")).to_be_visible()
    expect(page.get_by_role("progressbar", name="Run progress")).to_be_hidden()
    assert "?run=" in page.url
    successful_url = page.url
    page.reload()
    ledger = page.get_by_role("link", name="Download order ledger")
    expect(ledger).to_be_visible()
    with page.expect_download() as received:
        ledger.click()
    reference_ledger, _ = sample_comparison_artifacts()
    assert Path(received.value.path()).read_bytes() == reference_ledger
    expect(page.get_by_role("link", name="Download HTML report")).to_be_visible()
    expect(page.get_by_role("link", name="Download replay manifest")).to_be_visible()
    comparison = page.get_by_role("region", name="Strategy comparison")
    portfolios = comparison.get_by_role("table", name="Portfolio results")
    dca = portfolios.get_by_role("row").filter(
        has=page.get_by_role("rowheader", name="DCA", exact=True))
    dip = portfolios.get_by_role("row").filter(
        has=page.get_by_role("rowheader", name="DipDCA", exact=True))
    expect(dca.get_by_role("cell", name="1,875.49", exact=True)).to_be_visible()
    expect(dca.get_by_role("cell", name="4.19%", exact=True)).to_be_visible()
    expect(dip.get_by_role("cell", name="1,862.67", exact=True)).to_be_visible()
    expect(dip.get_by_role("cell", name="-12.82", exact=True)).to_be_visible()
    expect(dip.get_by_role("cell", name="879.08", exact=True)).to_be_visible()
    expect(dip.get_by_role("cell", name="386 h", exact=True)).to_be_visible()
    expect(comparison).to_contain_text("Monetary values in USD.")
    expect(portfolios.locator('[aria-sort="descending"]')).to_contain_text("Final equity")
    portfolios.get_by_role("button", name="Sort by Portfolio", exact=True).click()
    expect(portfolios.locator('[aria-sort="ascending"]')).to_contain_text("Portfolio")
    expect(portfolios.get_by_role("rowheader").first).to_have_text("Buy and hold")
    expect(comparison.get_by_role("img", name="Equity over time")).to_be_visible()
    expect(comparison.get_by_role("list", name="Portfolio legend")).to_contain_text("DipDCA")
    expect(comparison.get_by_text("Bar timestamp (UTC)", exact=True)).to_be_visible()

    ledger_filter = comparison.get_by_label("Ledger portfolio")
    expect(ledger_filter).to_have_value("DCA")
    expect(comparison.locator("#order-range")).to_contain_text("Orders 1–25 of")
    comparison.get_by_role("button", name="Next orders").click()
    expect(comparison.locator("#order-range")).to_contain_text("Orders 26–50 of")
    ledger_filter.select_option("DipDCA")
    expect(comparison.locator("#order-range")).to_contain_text("Orders 1–25 of")
    with StringIO(reference_ledger.decode("utf-8"), newline="") as stream:
        dip_orders = [row for row in csv.DictReader(stream) if row["strategy"] == "DipDCA"]
    reasons = {"filled": "Filled", "daily_limit": "Skipped · Daily limit",
               "below_min_notional": "Skipped · Below minimum order",
               "insufficient_cash": "Skipped · Insufficient cash"}
    expected = [reasons[row["status"]] for row in dip_orders[:25]]
    expect(comparison.locator("#order-table tbody tr td:nth-child(4)")).to_have_text(expected)
    skipped = next(row["status"] for row in dip_orders if row["status"] != "filled")
    status_filter = comparison.get_by_label("Order status")
    status_filter.select_option(skipped)
    expect(comparison.locator("#order-range")).to_contain_text("Orders 1–")
    rejected = min(25, sum(row["status"] == skipped for row in dip_orders))
    expect(comparison.locator("#order-table tbody tr td:nth-child(4)")).to_have_text([reasons[skipped]] * rejected)
    ledger_filter.select_option("Cash")
    expect(comparison.locator("#order-range")).to_have_text("No orders match the selected filters.")
    expect(comparison.get_by_role("button", name="Next orders")).to_be_disabled()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.get_by_label("Market data").set_input_files(
        {"name": "broken.csv", "mimeType": "text/csv",
         "buffer": b"timestamp,open,high,low,close\n2024-01-01T00:00:00Z,40,40,40,40\n"})
    page.get_by_role("button", name="Start backtest").click()
    expect(page.locator("#error")).to_contain_text("Missing volume column")
    expect(page.get_by_role("status")).to_have_text("succeeded")
    expect(ledger).to_be_visible()
    assert page.url == successful_url
    page.goto("http://127.0.0.1:8765")
    history = page.get_by_role("region", name="Run history")
    older = history.locator(f'a[href="?{successful_url.split("?", 1)[1]}"]')
    older.click()
    expect(ledger).to_be_visible()
    assert page.url == successful_url
    expect(comparison.get_by_role("table", name="Portfolio results")).to_be_visible()

    page.get_by_label("Saved dataset").select_option(legacy_id)
    page.get_by_role("button", name="Start backtest").click()
    expect(page.get_by_role("status")).to_have_text("failed", timeout=90000)
    expect(page.locator("#diagnostic")).not_to_be_empty()
    expect(ledger).to_have_count(0)
    expect(comparison).to_be_hidden()
    newest = page.request.get("http://127.0.0.1:8765/v1/runs?limit=1").json()
    second = page.request.get(f"http://127.0.0.1:8765/v1/runs?limit=1&before={newest['next']}").json()
    assert newest["runs"][0]["state"] == "failed"
    assert second["runs"][0]["id"] == successful_url.split("run=")[1]
    # A legacy run can be opened with the downloads it originally published.
    def legacy_run(route):
        response = route.fetch()
        data = response.json()
        data["resolved_spec"] = None
        for name in ("summary.json", "equity.json"):
            data["artifacts"].pop(name)
        route.fulfill(response=response, json=data)

    status_url = "http://127.0.0.1:8765/v1/runs/" + successful_url.split("run=")[1]
    page.route(status_url, legacy_run)
    page.goto(successful_url)
    expect(comparison).to_contain_text("Comparison preview is unavailable")
    expect(ledger).to_be_visible()
    expect(page.get_by_role("button", name="Repeat exactly")).to_be_hidden()
    expect(page.get_by_role("button", name="Edit a copy")).to_be_visible()
    page.unroute(status_url, legacy_run)

    page.goto("http://127.0.0.1:8765")
    dataset = page.get_by_label("Saved dataset")
    option = dataset.locator("option").filter(has_text="PARQUET")
    expect(option).to_have_count(1)
    dataset.select_option(option.get_attribute("value"))
    expect(page.locator("#dataset-note")).to_contain_text("2 hourly bars")
    page.route("**/v1/datasets?*", lambda route: route.abort())
    strategy = page.get_by_label("Strategy", exact=True)
    strategy.select_option("DipDCA")
    capital = page.get_by_label("Initial capital")
    capital.fill("1900")
    settings = page.get_by_text("Execution and strategy settings", exact=True)
    settings.click()
    fee = page.get_by_label("Fee (fraction)", exact=True)
    original_fee = fee.input_value()
    fee.fill("-0.1")
    settings.click()
    expect(fee).to_be_hidden()
    start = page.get_by_role("button", name="Start backtest")
    start.click()
    error = page.locator("#error")
    expect(error).to_be_visible()
    expect(error).to_have_text("Fee (fraction): " + fee.evaluate("(input) => input.validationMessage"))
    expect(fee).to_be_visible()
    expect(fee).to_be_focused()
    expect(fee).to_have_attribute("aria-invalid", "true")
    expect(fee).to_have_accessible_description(error.inner_text())
    expect(fee).to_have_value("-0.1")
    expect(capital).to_have_value("1900")
    expect(dataset).to_have_value(option.get_attribute("value"))
    expect(strategy).to_have_value("DipDCA")
    expect(page.get_by_role("status")).to_have_text("Waiting for a run")
    fee.fill(original_fee)
    expect(error).to_be_empty()
    expect(fee).not_to_have_attribute("aria-invalid", "true")
    settings.click()
    with page.expect_response(
        lambda response: response.url.endswith("/v1/runs") and response.status == 202,
    ) as received:
        page.get_by_role("button", name="Start backtest").click()
    submitted = received.value.request.post_data_json
    assert submitted["dataset"] == option.get_attribute("value")
    assert submitted["options"]["capital"] == 1900
    assert submitted["options"]["fee"] == float(original_fee)
    expect(page).to_have_url("http://127.0.0.1:8765/?run=" + received.value.json()["id"])
    expect(page.get_by_role("status")).to_have_text("succeeded", timeout=90000)
    single = page.get_by_role("region", name="Portfolio performance")
    expect(single).to_contain_text("Monetary values in quote units.")
    single_row = single.get_by_role("table", name="Portfolio results").get_by_role("row").last
    expect(single_row.get_by_role("rowheader")).to_have_text("DipDCA")
    expect(single_row.get_by_role("cell").nth(2)).to_have_text("—")
    expect(single.get_by_role("img", name="Equity over time")).to_be_visible()
    page.goto(successful_url)
    dataset = page.get_by_label("Saved dataset")
    original_dataset = page.request.get(status_url).json()["dataset"]
    dataset.select_option(original_dataset)
    strategy = page.get_by_label("Strategy", exact=True)
    strategy.select_option("all")
    capital = page.get_by_label("Initial capital")
    capital.fill("1800")
    page.get_by_label("Order amount").fill("10")
    page.get_by_label("Daily buy limit").fill("10")
    page.get_by_role("spinbutton", name="Minimum order", exact=True).fill("1")
    page.get_by_text("Execution and strategy settings", exact=True).click()
    fee = page.get_by_label("Fee (fraction)", exact=True)
    fee.fill("0.0025")
    page.get_by_role("button", name="Start backtest").click()
    expect(page).not_to_have_url(successful_url)
    expect(page.get_by_role("status")).to_have_text("succeeded", timeout=90000)
    original_url = page.url
    original_id = parse_qs(urlsplit(original_url).query)["run"][0]
    status_url = "http://127.0.0.1:8765/v1/runs/" + original_id
    original = page.request.get(status_url).json()
    assert original["resolved_spec"] is not None
    assert original["origin_run_id"] is None
    page.reload()

    saved = page.get_by_role("region", name="Effective settings")

    def selected_settings(run_id, expected_capital):
        expect(page.locator("#metadata")).to_contain_text(run_id)
        expect(saved.locator("dt", has_text="Initial capital").locator("+ dd")).to_have_text(expected_capital)
        expect(saved.locator("dt", has_text="Fee (fraction)").locator("+ dd")).to_have_text("0.0025")

    selected_settings(original_id, "1800")
    expect(fee).to_have_value("0.001")
    expect(saved.locator("dt", has_text="Slippage (fraction)").locator("+ dd")).to_have_text("0.0005")
    expect(saved.locator("dt", has_text="Daily buy limit").locator("+ dd")).to_have_text("10")
    expect(saved.locator("dt", has_text="Order amount override").locator("+ dd")).to_have_text("10")
    expect(saved.locator("dt", has_text="Minimum order").locator("+ dd")).to_have_text("1")
    saved.get_by_text("Strategy parameters", exact=True).click()
    expect(saved.get_by_role("heading", name="DipDCA", exact=True)).to_be_visible()
    expect(saved.locator("dt", has_text="Daily reserve allocation").locator("+ dd")).to_have_text("10")
    original_settings = saved.text_content()
    repeat = page.get_by_role("button", name="Repeat exactly")
    edit = page.get_by_role("button", name="Edit a copy")
    expect(repeat).to_be_enabled()
    repeat_url = status_url + "/repeat"
    def reject_repeat(route):
        route.fulfill(status=409, json={"detail": "The original build is unavailable."})

    page.route(repeat_url, reject_repeat)
    repeat.click()
    expect(page.locator("#run-action-error")).to_have_text("The original build is unavailable.")
    expect(repeat).to_be_enabled()
    assert page.url == original_url
    page.unroute(repeat_url, reject_repeat)

    edit.click()
    expect(dataset).to_have_value(original["dataset"])
    expect(capital).to_have_value("1800")
    expect(fee).to_have_value("0.0025")
    expect(strategy).to_have_value("all")
    expect(page.get_by_role("spinbutton", name="Minimum order", exact=True)).to_have_value("1")
    note = page.locator("#copy-note")
    expect(note).to_contain_text(original["id"][:8])
    expect(note).to_be_in_viewport()
    expect(strategy).to_be_in_viewport()
    expect(strategy).to_be_focused()
    assert page.url == original_url
    capital.fill("1950")
    confirmation = []

    def keep_draft(dialog):
        confirmation.append(dialog.message)
        dialog.dismiss()

    page.once("dialog", keep_draft)
    edit.click()
    assert confirmation == ["Replace the current draft with a copy of this run?"]
    expect(capital).to_have_value("1950")
    selected_settings(original_id, "1800")
    with page.expect_response(lambda response: response.url == "http://127.0.0.1:8765/v1/runs"
                              and response.request.method == "POST" and response.status == 202) as received:
        page.get_by_role("button", name="Start backtest").click()
    copied_id = received.value.json()["id"]
    assert copied_id != original_id
    copied_url = "http://127.0.0.1:8765/?run=" + copied_id
    expect(page).to_have_url(copied_url)
    expect(page.get_by_role("status")).to_have_text("succeeded", timeout=90000)
    copied = page.request.get("http://127.0.0.1:8765/v1/runs/" + copied_id).json()
    assert copied["dataset"] == original["dataset"]
    assert copied["options"] == {**original["options"], "capital": 1950}
    assert copied["origin_run_id"] == original_id and copied["origin_kind"] == "copy"
    assert page.request.get(status_url).json()["options"] == original["options"]
    selected_settings(copied_id, "1950")
    page.reload()
    selected_settings(copied_id, "1950")

    copy_row = history.locator(f'li[data-id="{copied_id}"]')
    expect(copy_row).to_contain_text("Copy of run " + original_id[:8])
    original_history_link = history.locator(f'li[data-id="{original_id}"] > a')
    original_history_link.click()
    expect(page).to_have_url(original_url)
    selected_settings(original_id, "1800")
    with page.expect_response(lambda response: response.url == repeat_url and response.status == 202) as received:
        repeat.click()
    repeated_id = received.value.json()["id"]
    assert repeated_id not in (original_id, copied_id)
    repeated_url = "http://127.0.0.1:8765/?run=" + repeated_id
    expect(page).to_have_url(repeated_url)
    expect(page.get_by_role("status")).to_have_text("succeeded", timeout=90000)
    repeated = page.request.get("http://127.0.0.1:8765/v1/runs/" + repeated_id).json()
    assert repeated["dataset"] == original["dataset"]
    assert repeated["resolved_spec"] == original["resolved_spec"]
    assert repeated["origin_run_id"] == original_id and repeated["origin_kind"] == "repeat"
    selected_settings(repeated_id, "1800")
    assert saved.text_content() == original_settings

    for navigate, url, run_id, amount in [
        (page.go_back, original_url, original_id, "1800"),
        (page.go_back, copied_url, copied_id, "1950"),
        (page.go_forward, original_url, original_id, "1800"),
        (page.go_forward, repeated_url, repeated_id, "1800"),
    ]:
        navigate()
        expect(page).to_have_url(url)
        selected_settings(run_id, amount)

    page.reload()
    selected_settings(repeated_id, "1800")
    origin = page.locator("#run-origin")
    expect(origin).to_contain_text("Exact repeat of run")
    origin.get_by_role("link", name=original_id[:8]).click()
    expect(page).to_have_url(original_url)
    selected_settings(original_id, "1800")
    copy_row.get_by_role("link", name="All strategies · " + copied_id[:8]).click()
    expect(origin).to_contain_text("Copy of run")
    origin.get_by_role("link", name=original_id[:8]).click()
    expect(page).to_have_url(original_url)
    selected_settings(original_id, "1800")

    dataset.select_option(original_dataset)
    page.get_by_label("Evaluation", exact=True).select_option("windows")
    page.get_by_label("Strategy", exact=True).select_option("MomentumSMA")
    page.get_by_label("Test length").fill("2")
    page.get_by_role("button", name="Start backtest").click()
    windows_view = page.get_by_role("region", name="Walk-forward results")
    expect(windows_view).to_be_visible(timeout=90000)
    expect(windows_view.locator("tbody tr")).to_have_count(4)
    expect(windows_view).to_contain_text("Arithmetic mean")
    expect(saved.locator("dt", has_text="Test length").locator("+ dd")).to_have_text("2")
    window_url = page.url
    page.reload()
    expect(windows_view).to_be_visible()
    page.get_by_role("button", name="Repeat exactly").click()
    expect(page).not_to_have_url(window_url)
    expect(windows_view).to_be_visible(timeout=90000)
    expect(windows_view.locator("tbody tr")).to_have_count(4)
    page.get_by_role("button", name="Edit a copy").click()
    expect(page.get_by_label("Evaluation", exact=True)).to_have_value("windows")
    expect(page.get_by_label("Test length")).to_have_value("2")
    page.unroute("**/v1/datasets?*")
    verify_dataset_validation(page)
    page.unroute_all()
    verify_rule_workflow(page)
    verify_rule_document_workflow(page)
    browser.close()


@pytest.mark.parametrize(
    ("mode", "edited_interval", "switch_to_search"),
    [("standard", None, False), ("windows", None, False), ("standard", 18, False),
     ("search", None, False), ("standard", 18, True)],
)
def test_copy_preserves_nested_strategy_params(platform_services, mode, edited_interval, switch_to_search):
    base = "http://127.0.0.1:8765"
    headers = {"X-QBT-Request": "1"}
    searching = mode == "search"
    strategy = "MomentumSMA" if searching else "DCA"
    params = {"lookback": 20} if searching else {"dca_interval": 12}
    search = {
        "space": (
            [{"id": "dca_amount", "values": [10, 20]}] if switch_to_search
            else [{"id": "buy_threshold", "values": [0.01, 0.02]}]
        ),
        "method": {"grid": {}},
        "objective": {"metric": "sharpe_ratio", "direction": "maximize"},
    }
    windows = {"train_months": 1, "test_months": 2, "step_months": 1}
    with sync_playwright() as playwright:
        chrome = shutil.which("google-chrome") or shutil.which("chromium")
        browser = playwright.chromium.launch(executable_path=chrome)
        try:
            page = browser.new_page()
            uploaded = page.request.post(
                base + "/v1/datasets", data=Path("data/sample_btc_1h.csv").read_bytes(),
                headers={**headers, "Content-Type": "text/csv"},
            )
            assert uploaded.status == 201, uploaded.text()
            payload = {"dataset": uploaded.json()["id"], "options": {"strategy": strategy, "params": params}}
            if mode == "windows":
                payload["windows"] = windows
            if searching:
                payload["search"] = search
            original = page.request.post(base + "/v1/runs", data=payload, headers=headers)
            assert original.status == 202, original.text()
            original_id = original.json()["id"]
            page.goto(base + "/?run=" + original_id)
            page.get_by_role("button", name="Edit a copy", exact=True).click()
            expect(page.get_by_label("Evaluation", exact=True)).to_have_value(mode)
            interval = page.locator('input[name="dca_interval"]')
            if not searching:
                expect(interval).to_have_value("12")
            if edited_interval is not None:
                page.get_by_text("Execution and strategy settings", exact=True).click()
                interval.fill(str(edited_interval))
            if switch_to_search:
                page.get_by_label("Evaluation", exact=True).select_option("search")
                expect(interval).to_be_disabled()
                page.get_by_label("Search specification (JSON)").fill(json.dumps(search))
            with page.expect_response(lambda r: r.url == base + "/v1/runs" and r.request.method == "POST") as received:
                page.get_by_role("button", name="Start backtest").click()
            result = received.value
            assert result.status == 202, result.text()
            sent = result.request.post_data_json
            assert sent["origin_run_id"] == original_id
            assert sent.get("windows") == (windows if mode == "windows" else None)
            saved = page.request.get(base + "/v1/runs/" + result.json()["id"]).json()
            if searching or switch_to_search:
                fixed = {"dca_interval": edited_interval} if switch_to_search else params
                assert sent["search"] == search
                assert saved["resolved_spec"]["search"]["fixed"] == fixed
                assert sent["options"]["params"] == fixed
            if edited_interval is None:
                assert sent["options"]["params"] == params
                assert "dca_interval" not in sent["options"]
                assert saved["options"]["params"] == params
            elif not switch_to_search:
                assert "dca_interval" not in sent["options"].get("params", {})
                assert saved["options"]["dca_interval"] == edited_interval
            if mode == "standard" and edited_interval is None:
                # The visible input stays edited, but the nested overrides belong to the copy only.
                with page.expect_response(
                    lambda r: r.url == base + "/v1/runs" and r.request.method == "POST"
                ) as next_received:
                    page.get_by_role("button", name="Start backtest").click()
                next_result = next_received.value
                assert next_result.status == 202, next_result.text()
                fresh = next_result.request.post_data_json
                assert "origin_run_id" not in fresh
                assert "params" not in fresh["options"]
                assert fresh["options"]["dca_interval"] == 12
        finally:
            browser.close()


def main():
    with sync_playwright() as playwright:
        run(playwright)


def test_platform_browser(platform_services):
    main()


if __name__ == "__main__":
    main()
