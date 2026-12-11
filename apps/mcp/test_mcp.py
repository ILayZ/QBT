"""Unit and end-to-end checks for the QBT MCP stdio server."""

import asyncio
import json
import os
import sys
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from time import monotonic
from unittest.mock import patch
from uuid import UUID, uuid4

import httpx
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

SERVER = Path(__file__).with_name("qbt_mcp.py").resolve()
if str(SERVER.parent) not in sys.path:
    sys.path.insert(0, str(SERVER.parent))
import qbt_mcp  # noqa: E402 - direct execution needs the server directory on sys.path first.

SAMPLE = SERVER.parents[2] / "data" / "sample_btc_1h.csv"
BASE = os.environ.get("QBT_URL", "http://127.0.0.1:8765")
ENV = {key: os.environ[key] for key in ("QBT_URL", "QBT_ACCOUNT_ID", "QBT_TOKEN", "QBT_PROJECT")
       if key in os.environ}
TOOLS = {"list_datasets", "get_dataset", "list_strategies", "validate_run", "submit_backtest",
         "get_run", "cancel_run", "read_artifact"}


@contextmanager
def mock_qbt(handler, *, url="http://127.0.0.1:8765", account=None, token=None, project=None):
    real_client = httpx.AsyncClient
    transport = httpx.MockTransport(handler)
    with (
        patch.object(qbt_mcp, "QBT_URL", url),
        patch.object(qbt_mcp, "ACCOUNT_ID", account),
        patch.object(qbt_mcp, "TOKEN", token),
        patch.object(qbt_mcp, "PROJECT", project),
        patch.object(qbt_mcp.httpx, "AsyncClient",
                     lambda **kwargs: real_client(transport=transport, **kwargs)),
    ):
        yield


def test_api_url_preserves_prefix():
    with (
        patch.object(qbt_mcp, "QBT_URL", "https://host/qbt"),
        patch.object(qbt_mcp, "PROJECT", None),
    ):
        assert str(qbt_mcp.api_url("/v1/datasets")) == "https://host/qbt/v1/datasets"
        assert str(qbt_mcp.api_url("v1/datasets")) == "https://host/qbt/v1/datasets"
        absolute = "https://host/qbt/v1/runs/1/artifacts/summary.json"
        assert str(qbt_mcp.api_url(absolute)) == absolute

    with (
        patch.object(qbt_mcp, "QBT_URL", "https://host/qbt/"),
        patch.object(qbt_mcp, "PROJECT", "proj-1"),
    ):
        assert str(qbt_mcp.api_url("/v1/datasets")) == "https://host/qbt/v1/datasets?project=proj-1"
        assert str(qbt_mcp.api_url("https://evil.example/a")) == "https://evil.example/a"

    with (
        patch.object(qbt_mcp, "QBT_URL", "http://127.0.0.1:8765"),
        patch.object(qbt_mcp, "PROJECT", None),
    ):
        assert str(qbt_mcp.api_url("/v1/datasets")) == "http://127.0.0.1:8765/v1/datasets"


def test_submit_backtest_returns_key_on_network_error():
    def fail(req):
        raise httpx.ConnectError("connection refused", request=req)

    with mock_qbt(fail):
        auto = asyncio.run(qbt_mcp.submit_backtest("ds-1", {"strategy": "DCA"}))
        assert auto["error"]["status"] is None, auto
        assert "unreachable" in auto["error"]["detail"].lower(), auto
        assert UUID(auto["idempotency_key"]).version == 4, auto

        explicit = asyncio.run(
            qbt_mcp.submit_backtest("ds-1", {"strategy": "DCA"}, idempotency_key="retry-key-1")
        )
        assert explicit["error"]["status"] is None, explicit
        assert explicit["idempotency_key"] == "retry-key-1", explicit


def test_non_json_2xx_returns_structured_error():
    def html_200(_req):
        return httpx.Response(200, text="<html>not json</html>",
                              headers={"content-type": "text/html"})

    with mock_qbt(html_200):
        result = asyncio.run(qbt_mcp.request("GET", "/v1/datasets"))
        assert result["error"]["status"] == 200, result
        assert "json" in result["error"]["detail"].lower(), result

        listed = asyncio.run(qbt_mcp.list_datasets())
        assert listed["error"]["status"] == 200, listed


def test_read_text_truncates_at_1_mib():
    oversized = b"a" * (qbt_mcp.MAX_ARTIFACT_BYTES + 128)
    with mock_qbt(lambda _req: httpx.Response(200, content=oversized)):
        text = asyncio.run(qbt_mcp.request("GET", "/v1/runs/1/artifacts/orders.csv", text=True))
    suffix = '\n{"truncated": true}'
    assert text.endswith(suffix)
    assert text[:-len(suffix)] == "a" * qbt_mcp.MAX_ARTIFACT_BYTES

    exact = b"b" * qbt_mcp.MAX_ARTIFACT_BYTES
    with mock_qbt(lambda _req: httpx.Response(200, content=exact)):
        text = asyncio.run(qbt_mcp.request("GET", "/v1/runs/1/artifacts/orders.csv", text=True))
    assert text == "b" * qbt_mcp.MAX_ARTIFACT_BYTES


def test_cross_origin_artifact_rejected():
    called = []

    def handler(req):
        called.append(str(req.url))
        if req.url.path == "/qbt/v1/runs/run-1":
            return httpx.Response(200, json={
                "id": "run-1", "state": "succeeded", "progress": {}, "error": None,
                "error_class": None, "resolved_spec": None,
                "artifacts": {"summary.json": "https://evil.example/summary.json"},
            })
        return httpx.Response(200, text="should not be fetched")

    with mock_qbt(handler, url="https://host/qbt"):
        for bad_url in ("https://evil.example/v1/runs/1/artifacts/summary.json",
                        "//evil.example/secret"):
            result = asyncio.run(qbt_mcp.request("GET", bad_url, text=True))
            assert result["error"]["status"] is None, result
            assert "outside" in result["error"]["detail"].lower(), result
        assert called == []

        via_tool = asyncio.run(qbt_mcp.read_artifact("run-1", "summary.json"))
        assert via_tool["error"]["status"] is None, via_tool
        assert "outside" in via_tool["error"]["detail"].lower(), via_tool
        assert called == ["https://host/qbt/v1/runs/run-1"]


def test_basic_auth_over_http_non_loopback_rejected():
    called = []

    def ok(req):
        called.append(str(req.url))
        return httpx.Response(200, json={"datasets": []})

    with mock_qbt(ok, url="http://api.example.com/qbt", account="acc", token="secret"):
        rejected = asyncio.run(qbt_mcp.request("GET", "/v1/datasets"))
        assert rejected["error"]["status"] is None, rejected
        assert "http" in rejected["error"]["detail"].lower(), rejected
        assert called == []

    for allowed_url in ("http://127.0.0.1:8765", "http://localhost:8765",
                        "http://[::1]:8765", "https://api.example.com/qbt"):
        with mock_qbt(ok, url=allowed_url, account="acc", token="secret"):
            assert asyncio.run(qbt_mcp.request("GET", "/v1/datasets")) == {"datasets": []}
    assert len(called) == 4


def test_get_run_snapshot_variants_and_search_artifact():
    calls = []
    hashes = {"executable_xxh3_128": "executable", "bars_xxh3_128": "bars"}
    search = {"version": 1, "strategy": "DCA", "fixed": {"dca_interval": 12}}
    variants = {
        "standard": ({"manifest": {**hashes, "command": "run"}}, {"manifest": hashes}),
        "walk-forward": ({"manifest": {**hashes, "command": "walk-forward"}}, {"manifest": hashes}),
        "search": ({"version": 1, "build": {}, "dataset": {}, "search": search}, {"search": search}),
        "legacy": (None, None),
        "status-only": (None, None),
    }

    def handler(req):
        calls.append(req.url.path)
        if req.url.path.endswith("/artifacts/search.json"):
            return httpx.Response(200, text='{"trials":[]}')
        name = req.url.path.split("/")[-1]
        if name == "unknown":
            return httpx.Response(404, json={"detail": "Run not found"})
        if name == "inaccessible":
            return httpx.Response(403, json={"detail": "Access denied"})
        snapshot, _ = variants[name]
        artifacts = {
            "search.json": "/v1/runs/search/artifacts/search.json",
            "report.html": "/v1/runs/search/artifacts/report.html",
        } if name == "search" else {}
        return httpx.Response(200, json={
            "id": name, "state": "running" if name == "status-only" else "succeeded",
            "progress": {"stage": "running" if name == "status-only" else "published"},
            "error": None, "error_class": None,
            **({"resolved_spec": snapshot} if name != "status-only" else {}),
            "artifacts": artifacts,
        })

    with mock_qbt(handler):
        for name, (_, expected) in variants.items():
            run = asyncio.run(qbt_mcp.get_run(name))
            assert run["id"] == name
            assert run["resolved_spec"] == expected
        run = asyncio.run(qbt_mcp.get_run("search"))
        assert run["artifacts"]["report.html"].endswith("/search/artifacts/report.html")
        assert asyncio.run(qbt_mcp.read_artifact("search", "search.json")) == '{"trials":[]}'
        assert calls[-2:] == ["/v1/runs/search", "/v1/runs/search/artifacts/search.json"]
        before = list(calls)
        rejected = asyncio.run(qbt_mcp.read_artifact("search", "report.html"))
        assert rejected["error"]["status"] == 415
        assert calls == [*before, "/v1/runs/search"]
        for run_id, status, detail in (
            ("unknown", 404, "Run not found"),
            ("inaccessible", 403, "Access denied"),
            ("standard", 404, "Artifact unavailable"),
        ):
            before = list(calls)
            result = asyncio.run(qbt_mcp.read_artifact(run_id, "report.html"))
            assert result == {"error": {"status": status, "detail": detail}}
            assert calls == [*before, f"/v1/runs/{run_id}"]


def run_unit_tests():
    test_api_url_preserves_prefix()
    test_submit_backtest_returns_key_on_network_error()
    test_non_json_2xx_returns_structured_error()
    test_read_text_truncates_at_1_mib()
    test_cross_origin_artifact_rejected()
    test_basic_auth_over_http_non_loopback_rejected()
    test_get_run_snapshot_variants_and_search_artifact()


@asynccontextmanager
async def session(*, legacy=False, **env):
    parameters = StdioServerParameters(command=sys.executable, args=[str(SERVER)], env={**ENV, **env})
    async with stdio_client(parameters) as (read, write):
        async with ClientSession(read, write, read_timeout_seconds=45.0) as client:
            if legacy:
                await client.initialize()
            else:
                await client.discover()
            yield client


async def call(client, tool, **arguments):
    result = await client.call_tool(tool, arguments)
    assert not result.is_error, result
    structured = result.structured_content
    if structured is not None:
        return structured.get("result", structured)
    if tool == "read_artifact":
        return result.content[0].text
    values = [json.loads(block.text) for block in result.content]
    return values if tool == "list_datasets" else values[0]


def upload_sample():
    account, token = ENV.get("QBT_ACCOUNT_ID"), ENV.get("QBT_TOKEN")
    project = ENV.get("QBT_PROJECT")
    response = httpx.post(
        f"{BASE.rstrip('/')}/v1/datasets", timeout=30.0,
        auth=(account, token) if account and token else None,
        params={"project": project} if project else None,
        headers={"Content-Type": "text/csv", "X-QBT-Request": "1"},
        content=SAMPLE.read_bytes(),
    )
    assert response.status_code == 201, response.text
    return response.json()


async def wait_for_run(client, run_id):
    deadline = monotonic() + 60
    while True:
        run = await call(client, "get_run", run_id=run_id)
        if run["state"] not in {"queued", "running"} or monotonic() >= deadline:
            return run
        await asyncio.sleep(0.25)


async def verify(dataset):
    arguments = {"dataset_id": dataset["id"], "options": {"strategy": "DCA"}}
    key = f"mcp-test-{uuid4()}"
    async with session() as client:
        assert {tool.name for tool in (await client.list_tools()).tools} == TOOLS
        assert dataset in await call(client, "list_datasets")
        assert await call(client, "get_dataset", dataset_id=dataset["id"]) == dataset
        catalog = await call(client, "list_strategies")
        assert any(strategy["id"] == "DCA" for strategy in catalog["strategies"])

        validated = await call(client, "validate_run", **arguments)
        assert validated["valid"] is True, validated
        for tool in ("validate_run", "submit_backtest"):
            invalid = await call(client, tool, dataset_id=dataset["id"], options={"fee": 2})
            assert invalid["error"]["status"] == 422 and invalid["error"]["detail"], invalid
            if tool == "submit_backtest":
                assert UUID(invalid["idempotency_key"]).version == 4, invalid

        submitted = await call(client, "submit_backtest", **arguments, idempotency_key=key)
        assert submitted["idempotency_key"] == key, submitted
        run_id = submitted["id"]
        run = await wait_for_run(client, run_id)
        assert run["state"] == "succeeded", run
        assert run["progress"]["stage"] == "published"
        assert all(run["resolved_spec"]["manifest"][field] == validated["resolved_spec"]["manifest"][field]
                   for field in ("executable_xxh3_128", "bars_xxh3_128"))
        assert run["artifacts"]["report.html"].startswith(f"{BASE.rstrip('/')}/v1/runs/{run_id}/artifacts/report.html")
        summary = await call(client, "read_artifact", run_id=run_id, name="summary.json")
        assert json.loads(summary)["version"] == 1

        replay = await call(client, "submit_backtest", **arguments, idempotency_key=key)
        assert replay == {"id": run_id, "state": "succeeded", "idempotency_key": key}, replay

        windows = {"train_months": 1, "test_months": 2, "step_months": 1}
        walk_forward = await call(client, "submit_backtest", **arguments, windows=windows)
        assert UUID(walk_forward["idempotency_key"]).version == 4
        cancelled = await call(client, "cancel_run", run_id=walk_forward["id"])
        if "error" in cancelled:
            assert cancelled["error"]["status"] == 409, cancelled
        else:
            assert cancelled["state"] == "cancelled", cancelled
            assert (await call(client, "get_run", run_id=walk_forward["id"]))["state"] == "cancelled"

    async with session(legacy=True, QBT_PROJECT=str(uuid4())) as other:
        assert {tool.name for tool in (await other.list_tools()).tools} == TOOLS
        denied = await call(other, "get_run", run_id=run_id)
        assert set(denied) == {"error"} and denied["error"]["status"] in {404, 422}, denied


if __name__ == "__main__":
    run_unit_tests()
    if "--unit" not in sys.argv:
        asyncio.run(verify(upload_sample()))
