"""Rule-draft budget controls with no external provider or customer data."""

import asyncio
import json
import os
import subprocess
import sys
from contextlib import nullcontext
from pathlib import Path
from uuid import uuid4

import httpx2
import pytest
from fastapi.testclient import TestClient
from psycopg import OperationalError

import rule_draft_budget as quotas
import rule_drafts
from shared import LOCAL_PROJECT_ID, connect, initialize
from test_migrations import scratch_database

CONFIG = quotas.DraftBudget(33_000, 32_000, 500, 1, 2)
PLATFORM = str(Path(__file__).parent.resolve())
HEADERS = {"X-QBT-Request": "1"}
PROMPT = {"request": "Draft a crossover."}
ROUTE = "/v1/rule-drafts"


def configure(monkeypatch, budget=CONFIG):
    for field, (setting, _) in quotas.SETTINGS.items():
        monkeypatch.setenv(setting, str(getattr(budget, field)))


def test_config_and_usage(monkeypatch):
    for setting, _ in quotas.SETTINGS.values():
        monkeypatch.delenv(setting, raising=False)
    assert quotas.configured_budget() is None
    configure(monkeypatch)
    assert quotas.configured_budget() == CONFIG
    assert CONFIG.reservation == 33_000
    assert CONFIG.fits("a", "ñ") and not CONFIG.fits("a", "ñ" * 16_000)
    assert CONFIG.usage({"prompt_tokens": 30, "completion_tokens": 11}) == ("observed", 52, 30, 11)
    assert CONFIG.usage({"prompt_tokens": 10, "completion_tokens": 501}) == ("overage", 1012, 10, 501)
    assert CONFIG.usage({"prompt_tokens": False, "completion_tokens": 1}) == ("usage_unknown", None, None, None)
    assert CONFIG.usage({"completion_tokens": 500}) == ("usage_unknown", None, None, None)
    for value in ("0", "32999", "1.5", "1" * 100, "-1"):
        monkeypatch.setenv(quotas.SETTINGS["daily"][0], value)
        with pytest.raises(ValueError, match="Invalid rule draft budget"):
            quotas.configured_budget()
    monkeypatch.delenv(quotas.SETTINGS["daily"][0])
    with pytest.raises(ValueError, match="Invalid rule draft budget"):
        quotas.configured_budget()


def test_metered_exchange_uses_provider_output_bound_and_keeps_usage(monkeypatch):
    requests = []
    original = httpx2.AsyncClient

    class Body(httpx2.AsyncByteStream):
        async def __aiter__(self):
            yield b'{"choices":[],"usage":{"prompt_tokens":3,"completion_tokens":7}}'

    def send(request):
        requests.append(json.loads(request.content))
        return httpx2.Response(200, stream=Body())

    monkeypatch.setattr(rule_drafts.httpx2, "AsyncClient",
                        lambda **opts: original(**opts, transport=httpx2.MockTransport(send)))
    provider = rule_drafts.OpenAICompatibleProvider("https://provider.invalid/v1", "fixture", None)
    raw, receipt = asyncio.run(provider.complete_with_usage("system", "prompt", timeout=1, max_output_tokens=17))
    assert raw is None and receipt == {"prompt_tokens": 3, "completion_tokens": 7}
    assert requests[0]["max_completion_tokens"] == 17


class FakeProvider(rule_drafts.OpenAICompatibleProvider):
    def __init__(self):
        self.calls = 0
        self.response = {"prompt_tokens": 11, "completion_tokens": 3}
        self.timed_out = False

    async def complete_with_usage(self, system, user, *, timeout, max_output_tokens=None):
        self.calls += 1
        assert max_output_tokens == CONFIG.output_limit
        if self.timed_out:
            raise TimeoutError("do not expose")
        return '{"document":null,"questions":["Confirm timeframe?"]}', self.response


@pytest.fixture
def offline_api(monkeypatch):
    import api

    monkeypatch.setattr(api, "database_pool", lambda **_kwargs: nullcontext())
    monkeypatch.setattr(api, "initialize_runtime", lambda _role: None)
    monkeypatch.setattr(api, "access_mode", lambda: False)
    return api


def test_shared_mode_requires_config_before_provider(monkeypatch, offline_api):
    import projects

    for setting, _ in quotas.SETTINGS.values():
        monkeypatch.delenv(setting, raising=False)
    provider = FakeProvider()
    monkeypatch.setattr(rule_drafts, "configured_provider", lambda: provider)
    app = offline_api.app
    # Stub only the auth decision here. Real shared role and authorization
    # continue to be exercised in test_shared_roles.
    monkeypatch.setitem(app.dependency_overrides, projects.require_project, lambda: LOCAL_PROJECT_ID)
    monkeypatch.setattr(offline_api, "access_mode", lambda: True)
    with TestClient(app) as client:
        assert client.get("/v1/run-options").json()["rule_drafting"] is False
        assert client.post(ROUTE, json=PROMPT, headers=HEADERS).status_code == 503
        configure(monkeypatch)
        assert client.get("/v1/run-options").json()["rule_drafting"] is True

        def unavailable(*_args):
            raise OperationalError("do not expose")

        monkeypatch.setattr(quotas, "reserve", unavailable)
        response = client.post(ROUTE, json=PROMPT, headers=HEADERS)
        assert response.status_code == 503
        assert response.json() == {"detail": "Rule draft spend quota unavailable"}
    assert provider.calls == 0


@pytest.mark.db
def test_two_processes_cannot_reserve_same_budget_and_a_restart_keeps_it():
    child = """
import sys
from uuid import UUID
from rule_draft_budget import DraftBudget, DraftRejected, reserve
try:
    reserve(UUID(sys.argv[1]), DraftBudget(*map(int, sys.argv[2:])))
except DraftRejected as error:
    print(error.reason)
else:
    print("admitted")
"""
    with scratch_database():
        initialize()
        argv = [sys.executable, "-c", child, str(LOCAL_PROJECT_ID), "33000", "32000", "500", "1", "2"]
        env = {**os.environ, "PYTHONPATH": PLATFORM}
        a = subprocess.Popen(argv, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        b = subprocess.Popen(argv, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            replies = [p.communicate(timeout=10) for p in (a, b)]
            assert {a.returncode, b.returncode} == {0}, replies
            assert {stdout.strip() for stdout, _ in replies} == {"admitted", "budget"}
        finally:
            for process in (a, b):
                if process.poll() is None:
                    process.kill()
                    process.communicate()
        # A start after the previous processes are gone still cannot refill.
        assert subprocess.run(argv, env=env, check=True, capture_output=True, text=True,
                              timeout=10).stdout.strip() == "budget"
        with connect() as db:
            row = db.execute("SELECT state, reserved_nano_usd FROM qbt_rule_draft_calls").fetchone()
        assert row == {"state": "reserved", "reserved_nano_usd": 33_000}


@pytest.mark.db
def test_mixed_caps_and_project_isolation():
    with scratch_database():
        initialize()
        account, other = uuid4(), uuid4()
        with connect() as db:
            db.execute("INSERT INTO qbt_accounts (id, token_digest) VALUES (%s, %s)", (account, bytes(32)))
            db.execute("INSERT INTO qbt_projects (id, name, owner_id) VALUES (%s, 'Other', %s)", (other, account))
        quotas.reserve(LOCAL_PROJECT_ID, CONFIG)
        increased = quotas.DraftBudget(66_000, 32_000, 500, 1, 2)
        with pytest.raises(quotas.DraftRejected) as rejected:
            quotas.reserve(LOCAL_PROJECT_ID, increased)
        assert rejected.value.reason == "budget"
        quotas.reserve(other, increased)


@pytest.mark.db
def test_api_reservation_records_cost_and_never_refunds(monkeypatch, offline_api):
    configure(monkeypatch, quotas.DraftBudget(132_000, 32_000, 500, 1, 2))
    provider = FakeProvider()
    monkeypatch.setattr(rule_drafts, "configured_provider", lambda: provider)
    with scratch_database():
        initialize()
        with TestClient(offline_api.app, base_url="http://localhost") as client:
            response = client.post(ROUTE, json=PROMPT, headers=HEADERS)
            assert response.status_code == 200 and response.json()["questions"] == ["Confirm timeframe?"]
            provider.timed_out = True
            response = client.post(ROUTE, json=PROMPT, headers=HEADERS)
            assert response.status_code == 504 and "do not expose" not in response.text
            provider.timed_out = False
            provider.response = None
            assert client.post(ROUTE, json=PROMPT, headers=HEADERS).status_code == 502
            provider.response = {"prompt_tokens": 3, "completion_tokens": 501}
            assert client.post(ROUTE, json=PROMPT, headers=HEADERS).status_code == 502
            response = client.post(ROUTE, json=PROMPT, headers=HEADERS)
            assert response.status_code == 503 and "usage overage" in response.text
            assert provider.calls == 4
        with connect() as db:
            rows = db.execute("""
                SELECT state, reserved_nano_usd, estimated_nano_usd, input_tokens, output_tokens
                FROM qbt_rule_draft_calls ORDER BY reserved_at
            """).fetchall()
        assert [tuple(row.values()) for row in rows] == [
            ("observed", 33_000, 17, 11, 3),
            ("failed", 33_000, None, None, None),
            ("usage_unknown", 33_000, None, None, None),
            ("overage", 33_000, 1005, 3, 501),
        ]


@pytest.mark.db
@pytest.mark.parametrize(("receipt", "input_tokens", "output_tokens"), [
    ({"completion_tokens": 501}, None, 501),
    ({"prompt_tokens": 32_001, "completion_tokens": True}, 32_001, None),
])
def test_partial_usage_overage_blocks_later_calls(monkeypatch, offline_api, receipt, input_tokens, output_tokens):
    # A second call would fit the budget; only the durable overage blocks it.
    configure(monkeypatch, quotas.DraftBudget(66_000, 32_000, 500, 1, 2))
    provider = FakeProvider()
    provider.response = receipt
    monkeypatch.setattr(rule_drafts, "configured_provider", lambda: provider)
    with scratch_database():
        initialize()
        with TestClient(offline_api.app, base_url="http://localhost") as client:
            response = client.post(ROUTE, json=PROMPT, headers=HEADERS)
            assert response.status_code == 502
        with TestClient(offline_api.app, base_url="http://localhost") as client:
            response = client.post(ROUTE, json=PROMPT, headers=HEADERS)
            assert response.status_code == 503 and "usage overage" in response.text
        assert provider.calls == 1
        with connect() as db:
            rows = db.execute("""
                SELECT state, reserved_nano_usd, estimated_nano_usd, input_tokens, output_tokens
                FROM qbt_rule_draft_calls
            """).fetchall()
        assert [tuple(row.values()) for row in rows] == [
            ("overage", 33_000, None, input_tokens, output_tokens),
        ]


@pytest.mark.db
def test_rolling_rate_expires_without_refunding_reservations():
    budget = quotas.DraftBudget(363_000, 32_000, 500, 1, 2)
    with scratch_database():
        initialize()
        for _ in range(10):
            quotas.reserve(LOCAL_PROJECT_ID, budget)
        with pytest.raises(quotas.DraftRejected) as rejected:
            quotas.reserve(LOCAL_PROJECT_ID, budget)
        assert rejected.value.reason == "rate"
        with connect() as db:
            db.execute("UPDATE qbt_rule_draft_calls SET reserved_at = reserved_at - interval '62 seconds'")
        quotas.reserve(LOCAL_PROJECT_ID, budget)
        with connect() as db:
            total = db.execute("SELECT sum(reserved_nano_usd) AS total FROM qbt_rule_draft_calls").fetchone()
        assert total["total"] == 363_000
