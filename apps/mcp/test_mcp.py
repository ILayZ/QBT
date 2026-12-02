"""End-to-end check of the stdio server against a running QBT API and worker."""

import asyncio
import json
import os
import sys
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from time import monotonic
from uuid import UUID, uuid4

import httpx
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

SERVER = Path(__file__).with_name("qbt_mcp.py").resolve()
SAMPLE = SERVER.parents[2] / "data" / "sample_btc_1h.csv"
BASE = os.environ.get("QBT_URL", "http://127.0.0.1:8765")
ENV = {key: os.environ[key] for key in ("QBT_URL", "QBT_ACCOUNT_ID", "QBT_TOKEN", "QBT_PROJECT")
       if key in os.environ}
TOOLS = {"list_datasets", "get_dataset", "list_strategies", "validate_run", "submit_backtest",
         "get_run", "cancel_run", "read_artifact"}


@asynccontextmanager
async def session(**env):
    parameters = StdioServerParameters(command=sys.executable, args=[str(SERVER)], env={**ENV, **env})
    async with stdio_client(parameters) as (read, write):
        async with ClientSession(read, write, read_timeout_seconds=timedelta(seconds=45)) as client:
            await client.initialize()
            yield client


async def call(client, tool, **arguments):
    result = await client.call_tool(tool, arguments)
    assert not result.isError, result
    structured = getattr(result, "structuredContent", None)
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
    key = "mcp-test-1"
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

    async with session(QBT_PROJECT=str(uuid4())) as other:
        denied = await call(other, "get_run", run_id=run_id)
        assert set(denied) == {"error"} and denied["error"]["status"] in {404, 422}, denied


if __name__ == "__main__":
    asyncio.run(verify(upload_sample()))
