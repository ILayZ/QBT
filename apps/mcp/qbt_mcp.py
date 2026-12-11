import os
from typing import Any, Literal
from urllib.parse import quote
from uuid import uuid4

import httpx
from mcp.server.mcpserver import MCPServer

QBT_URL = os.environ.get("QBT_URL", "http://127.0.0.1:8765")
ACCOUNT_ID = os.environ.get("QBT_ACCOUNT_ID")
TOKEN = os.environ.get("QBT_TOKEN")
PROJECT = os.environ.get("QBT_PROJECT")
MAX_ARTIFACT_BYTES = 1024 * 1024
MANIFEST_HASHES = ("executable_xxh3_128", "bars_xxh3_128")
LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}
ArtifactName = Literal["summary.json", "orders.csv", "equity.json", "manifest.json", "search.json", "report.html"]

mcp = MCPServer("qbt")


def error(status: int | None, detail: Any) -> dict[str, Any]:
    return {"error": {"status": status, "detail": detail}}


def same_origin(url: httpx.URL, base: httpx.URL) -> bool:
    return (url.scheme, url.host, url.port) == (base.scheme, base.host, base.port)


def insecure_auth_url(url: httpx.URL) -> bool:
    return bool(ACCOUNT_ID and TOKEN) and url.scheme == "http" and url.host not in LOOPBACK_HOSTS


def api_url(path: str) -> httpx.URL:
    base = httpx.URL(QBT_URL)
    target = httpx.URL(path)
    if target.scheme or target.host:
        url = base.join(target)
    else:
        prefix = base.path.rstrip("/") + "/"
        url = base.copy_with(path=prefix, query=None, fragment=None).join(path.lstrip("/"))
    if PROJECT and same_origin(url, base):
        return url.copy_set_param("project", PROJECT)
    return url


async def read_text(response: httpx.Response) -> str:
    content = bytearray()
    async for chunk in response.aiter_bytes(chunk_size=65536):
        remaining = MAX_ARTIFACT_BYTES - len(content)
        content.extend(chunk[:remaining])
        if len(chunk) > remaining:
            return content.decode("utf-8", errors="ignore") + '\n{"truncated": true}'
    return content.decode("utf-8", errors="replace")


async def request(method: str, path: str, *, payload: dict | None = None,
                  idempotency_key: str | None = None, text: bool = False) -> Any:
    url = api_url(path)
    base = httpx.URL(QBT_URL)
    if not same_origin(url, base):
        return error(None, "Artifact URL points outside the QBT API")
    if insecure_auth_url(url):
        return error(None, "Refusing to send QBT credentials over plain HTTP to a non-loopback host")
    headers = {} if method == "GET" else {"X-QBT-Request": "1"}
    if idempotency_key is not None:
        headers["Idempotency-Key"] = idempotency_key.encode("utf-8")
    auth = (ACCOUNT_ID, TOKEN) if ACCOUNT_ID and TOKEN else None
    try:
        async with httpx.AsyncClient(auth=auth, timeout=30.0) as client:
            async with client.stream(method, url, json=payload, headers=headers) as response:
                if response.is_success and text:
                    return await read_text(response)
                await response.aread()
                if response.is_success:
                    try:
                        return response.json()
                    except ValueError:
                        return error(response.status_code, "Invalid JSON response from QBT API")
                try:
                    body = response.json()
                except ValueError:
                    body = None
                detail = body.get("detail", body) if isinstance(body, dict) else response.text
                return error(response.status_code, detail)
    except httpx.RequestError:
        return error(None, f"QBT API unreachable at {QBT_URL}")


def run_path(run_id: str) -> str:
    return "/v1/runs/" + quote(run_id, safe="")


def run_payload(dataset_id: str, options: dict, windows: dict | None) -> dict:
    payload = {"dataset": dataset_id, "options": options}
    if windows is not None:
        payload["windows"] = windows
    return payload


@mcp.tool()
async def list_datasets() -> list[dict] | dict[str, Any]:
    """List saved datasets and metadata in the selected QBT project."""
    result = await request("GET", "/v1/datasets")
    return result if "error" in result else result["datasets"]


@mcp.tool()
async def get_dataset(dataset_id: str) -> dict[str, Any]:
    """Get a saved dataset's metadata and hourly coverage by ID."""
    return await request("GET", "/v1/datasets/" + quote(dataset_id, safe=""))


@mcp.tool()
async def list_strategies() -> dict[str, Any]:
    """List strategies, defaults, and parameters supported by the running QBT API."""
    result = await request("GET", "/v1/run-options")
    return result if "error" in result else result["strategy_catalog"]


@mcp.tool()
async def validate_run(dataset_id: str, options: dict, windows: dict | None = None) -> dict[str, Any]:
    """Validate backtest options and optional walk-forward windows without submitting a run."""
    return await request("POST", "/v1/runs/validate", payload=run_payload(dataset_id, options, windows))


@mcp.tool()
async def submit_backtest(dataset_id: str, options: dict, windows: dict | None = None,
                          idempotency_key: str | None = None) -> dict[str, Any]:
    """Submit a backtest and return its ID, state, and key for safe retries."""
    key = str(uuid4()) if idempotency_key is None else idempotency_key
    result = await request("POST", "/v1/runs", payload=run_payload(dataset_id, options, windows),
                           idempotency_key=key)
    return {**result, "idempotency_key": key}


@mcp.tool()
async def get_run(run_id: str) -> dict[str, Any]:
    """Get run status, manifest hashes or the resolved search spec, and artifact URLs."""
    result = await request("GET", run_path(run_id))
    if "state" not in result:
        return result
    run = {key: result[key] for key in ("id", "state", "progress", "error", "error_class")}
    run["artifacts"] = {name: str(api_url(path)) for name, path in result["artifacts"].items()}
    run["resolved_spec"] = None
    snapshot = result.get("resolved_spec")
    if isinstance(snapshot, dict):
        manifest = snapshot.get("manifest")
        search = snapshot.get("search")
        if isinstance(manifest, dict):
            run["resolved_spec"] = {"manifest": {key: manifest[key] for key in MANIFEST_HASHES if key in manifest}}
        elif isinstance(search, dict):
            run["resolved_spec"] = {"search": search}
    return run


@mcp.tool()
async def cancel_run(run_id: str) -> dict[str, Any]:
    """Cancel a run that is queued or running."""
    return await request("POST", run_path(run_id) + "/cancel")


@mcp.tool()
async def read_artifact(run_id: str, name: ArtifactName) -> str | dict[str, Any]:
    """Read up to 1 MiB of a text artifact. Get the report.html URL from get_run."""
    if name == "report.html":
        return error(415, "HTML reports are not readable through MCP; use the artifact URL from get_run")
    run = await get_run(run_id)
    if "state" not in run:
        return run
    url = run["artifacts"].get(name)
    if url is None:
        return error(404, "Artifact unavailable")
    return await request("GET", url, text=True)


if __name__ == "__main__":
    mcp.run(transport="stdio")
