"""QA for the review-only draft route and its persistent rules."""

import json
import shutil
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

import rule_drafts

EXAMPLE = Path("examples/rules/sma-cross.json")
AUTH = {"X-QBT-Request": "1"}


def example_reply():
    return {"document": json.loads(EXAMPLE.read_text()), "assumptions": ["Use close price"], "questions": []}


def render(raw):
    from api import STRATEGY_CATALOG, validate_rule_document

    provider = rule_drafts.StubProvider([raw])
    return rule_drafts.draft(provider, "Draft a crossover", STRATEGY_CATALOG["rule_document"],
                             validate=validate_rule_document)


@pytest.mark.parametrize("fenced", [False, True])
def test_valid_draft(fenced):
    answer = example_reply()
    answer["document"]["revision"] = 17
    answer["irrelevant"] = "ignored"
    raw = json.dumps(answer)
    result = render(f"```json\n{raw}\n```" if fenced else raw)
    assert result == {"document": {**answer["document"], "revision": 1}, "assumptions": ["Use close price"],
                      "diagnostics": [], "valid": True}


def test_questions_and_malformed():
    assert render('{"document":null,"questions":["Which timeframe?"]}') == {
        "document": None, "questions": ["Which timeframe?"], "diagnostics": [],
    }
    for raw in ("not json", "[]", '{"document": {"entry": NaN}}', "x" * (64 * 1024 + 1)):
        result = render(raw)
        assert result["document"] is None
        assert result["diagnostics"] == [{"path": "", "message": "Provider returned malformed output"}]
        assert result["raw"] == raw[:2000]


@pytest.mark.parametrize("operator", ["exec", "__import__"])
def test_unrecognized_operator_stays_data(operator):
    answer = example_reply()
    answer["document"]["entry"]["when"] = {"op": operator}
    result = render(json.dumps(answer))
    assert result["valid"] is False
    assert result["document"]["entry"]["when"] == {"op": operator}
    assert any(err["path"].startswith("entry.when") for err in result["diagnostics"])


def test_api_configuration_quota_and_timeout(monkeypatch):
    import api

    for key in ("QBT_LLM_URL", "QBT_LLM_MODEL", "QBT_LLM_STUB_FILE"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(api, "initialize", lambda: None)
    monkeypatch.setattr(api, "access_mode", lambda: False)
    with TestClient(api.app, base_url="http://localhost") as client:
        route = "/v1/rule-drafts"
        assert not client.get("/v1/run-options").json()["rule_drafting"]
        assert client.post(route, json={"request": "Draft a rule"}, headers=AUTH).status_code == 404
        assert client.post(route, json={"request": "Draft a rule"}).status_code == 403
        assert client.post(f"{route}?project={uuid4()}", json={"request": "draft"}, headers=AUTH).status_code == 404

        reply = json.dumps(example_reply())
        stub = rule_drafts.StubProvider([reply] * 10)
        monkeypatch.setattr(rule_drafts, "configured_provider", lambda: stub)
        assert client.get("/v1/run-options").json()["rule_drafting"]
        for malformed in ("", " ", "x" * 2001):
            assert client.post(route, json={"request": malformed}, headers=AUTH).status_code == 422
        for _ in range(10):
            response = client.post(route, json={"request": "Draft a crossover"}, headers=AUTH)
            assert response.status_code == 200 and response.json()["valid"]
            assert response.headers["Cache-Control"] == "private, no-store"
        assert client.post(route, json={"request": "limit"}, headers=AUTH).status_code == 429

        class TimeoutProvider:
            def complete(self, system, user, *, timeout):
                assert timeout == 30
                raise TimeoutError("not a public error message")

        api.app.state.rule_draft_limit = rule_drafts.DraftLimit()
        monkeypatch.setattr(rule_drafts, "configured_provider", TimeoutProvider)
        response = client.post(route, json={"request": "timeout"}, headers=AUTH)
        assert response.status_code == 504
        assert response.json() == {"detail": "Rule draft provider timed out"}


def test_quota_project_boundaries(monkeypatch):
    clock = [0]
    monkeypatch.setattr(rule_drafts, "monotonic", lambda: clock[0])
    limit = rule_drafts.DraftLimit()
    a, b = uuid4(), uuid4()
    assert all(limit.take(a) for _ in range(10))
    assert not limit.take(a) and limit.take(b)
    clock[0] = 60
    assert limit.take(a) and len(limit.projects) == 1


def test_http_provider_uses_only_configured_target(monkeypatch):
    captured = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            data = self.rfile.read(int(self.headers["Content-Length"]))
            captured.append((self.path, self.headers.get("Authorization"), json.loads(data)))
            if self.path.startswith("/redirect/"):
                self.send_response(307)
                self.send_header("Location", "/unexpected")
                self.end_headers()
                return
            raw = json.dumps({"choices": [{"message": {"content": json.dumps(example_reply())}}]}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}"
            monkeypatch.setenv("QBT_LLM_URL", url + "/v1/")
            monkeypatch.setenv("QBT_LLM_MODEL", "test-model")
            monkeypatch.setenv("QBT_LLM_API_KEY", "fixture-key")
            monkeypatch.delenv("QBT_LLM_STUB_FILE", raising=False)
            provider = rule_drafts.configured_provider()
            assert json.loads(provider.complete("public catalog", "test prompt", timeout=5)) == example_reply()
            assert captured == [("/v1/chat/completions", "Bearer fixture-key", {
                "model": "test-model", "messages": [
                    {"role": "system", "content": "public catalog"},
                    {"role": "user", "content": "test prompt"},
                ],
            })]
            monkeypatch.setenv("QBT_LLM_URL", url + "/redirect")
            with pytest.raises(rule_drafts.ProviderError, match="Provider unavailable"):
                rule_drafts.configured_provider().complete("catalog", "prompt", timeout=5)
            assert [item[0] for item in captured] == ["/v1/chat/completions", "/redirect/chat/completions"]
        finally:
            server.shutdown()
            thread.join()


@pytest.mark.db
@pytest.mark.browser
def test_review_draft_edit_and_repeat_without_provider(monkeypatch, tmp_path):
    from playwright.sync_api import expect, sync_playwright

    from test_project_isolation import isolated_database, running_services

    stub = tmp_path / "draft.json"
    stub.write_text(json.dumps(example_reply()))
    monkeypatch.setenv("QBT_LLM_STUB_FILE", str(stub))
    with isolated_database(), running_services(False, worker=True) as base, sync_playwright() as pw:
        chrome = shutil.which("google-chrome") or shutil.which("chromium")
        browser = pw.chromium.launch(executable_path=chrome)
        try:
            page = browser.new_page(viewport={"width": 390, "height": 844})
            page.goto(base)
            page.get_by_label("Strategy", exact=True).select_option(label="Build a rule")
            page.get_by_label("Market data").set_input_files("data/sample_btc_1h.csv")
            prompt = page.get_by_role("textbox", name="Draft with AI")
            prompt.fill("Compare close with a 20-bar SMA.")
            submissions = []
            page.on("request", lambda r: submissions.append(r.url)
                    if r.method == "POST" and r.url.endswith("/v1/runs") else None)
            button = page.get_by_role("button", name="Generate draft")
            button.click()
            expect(page.locator("#rule-draft-status")).to_contain_text("Unsubmitted draft")
            expect(page.locator("#rule-draft-notes")).to_contain_text("Assumption: Use close price")
            assert not submissions
            period = page.get_by_label("Period", exact=True).first
            expect(period).to_have_value("20")
            period.fill("30")
            expect(page.locator("#rule-validation-status")).to_have_text("Rule is valid.")
            with page.expect_response(
                lambda res: res.request.method == "POST" and res.url.endswith("/v1/runs")
            ) as first:
                page.get_by_role("button", name="Start backtest").click()
            orig = first.value.json()["id"]
            expect(page.locator("#state")).to_have_text("succeeded", timeout=90000)
            orig_status = page.request.get(f"{base}/v1/runs/{orig}").json()
            rule = orig_status["options"]["rule"]
            assert rule["entry"]["when"]["right"]["spec"]["period"] == 30 and rule["revision"] == 1
            orig_ledger = page.request.get(base + orig_status["artifacts"]["orders.csv"]).body()

            stub.unlink()
            with page.expect_response(lambda res: res.url.endswith(f"/v1/runs/{orig}/repeat")) as repeat:
                page.get_by_role("button", name="Repeat exactly").click()
            repeated = repeat.value.json()["id"]
            expect(page.locator("#state")).to_have_text("succeeded", timeout=90000)
            repeated_status = page.request.get(f"{base}/v1/runs/{repeated}").json()
            assert repeated_status["options"]["rule"] == rule
            assert page.request.get(base + repeated_status["artifacts"]["orders.csv"]).body() == orig_ledger
        finally:
            browser.close()
