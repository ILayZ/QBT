# QBT local MCP server

Start the [QBT API and worker](../platform/README.md), then install the MCP server dependencies from the repository root using Python 3.10 or later (MCP Python SDK 2.x).

```bash
python -m pip install --require-hashes -r apps/mcp/requirements.lock
```

`requirements.lock` pins every package with hashes for Linux and Python 3.12, the
configuration CI tests against the live API and audits with `pip-audit`. On other
platforms or Python versions, install the supported version ranges instead with
`python -m pip install -r apps/mcp/requirements.txt`; CI checks those ranges on
Python 3.10 and 3.12 with the unit tests (`python apps/mcp/test_mcp.py --unit`).

To change a dependency, edit `requirements.txt`, then regenerate the lock on Linux
with Python 3.12:

```bash
docker run --rm -v "$PWD/apps/mcp:/w" -w /w python:3.12-slim-bookworm \
  sh -c 'pip install pip-tools && pip-compile --generate-hashes --no-emit-index-url --strip-extras \
    --output-file=requirements.lock requirements.txt'
```

Dependabot proposes weekly updates to the ranges in `requirements.txt` only; it
does not regenerate `requirements.lock`. Whoever changes `requirements.txt`,
including by merging a Dependabot pull request, regenerates the lock in the same
pull request with the command above. `python scripts/check_ci_pins.py` fails
when the lock misses a package from `requirements.txt` or pins a version outside
its range, so a raised minimum cannot merge with a stale lock. Locked versions
that are still inside the ranges change only when the lock is regenerated, for
example when `pip-audit` in CI reports an advisory.

The MCP client launches the server over stdio. Configure a client that accepts `mcpServers` with the following entry.

```json
{
  "mcpServers": {
    "qbt": {
      "command": "python",
      "args": ["apps/mcp/qbt_mcp.py"],
      "env": {"QBT_URL": "http://127.0.0.1:8765"}
    }
  }
}
```

Use the full path to `qbt_mcp.py` if the client starts in a different directory. Set `command` to the Python executable where you installed the dependencies.

| Environment variable | Purpose |
| --- | --- |
| `QBT_URL` | API base URL (path prefixes such as `https://host/qbt` are preserved). Defaults to `http://127.0.0.1:8765`. |
| `QBT_ACCOUNT_ID` | Account UUID for shared-mode HTTP Basic authentication. Requires `https://` for non-loopback hosts. |
| `QBT_TOKEN` | Token for that account. Supply it with `QBT_ACCOUNT_ID` in shared mode. |
| `QBT_PROJECT` | Project UUID sent by MCP. The platform returns HTTP 422 if it is missing in shared mode. Unset it for the default local project. The Python SDK example uses `QBT_PROJECT_ID`. |

Upload dataset files through the platform UI or API. In the MCP client, call `list_datasets` and `get_dataset` to select an input and `list_strategies` to see the running build’s strategy catalog. Use `validate_run` to check a request and `submit_backtest` to enqueue it. Both accept the API’s `options` object and optional walk-forward `windows`. Keep the `idempotency_key` returned by `submit_backtest` (included even on error responses) to retry the same submission safely.

Poll `get_run` with the run ID or use `cancel_run` while it is queued or running. For a search run, `get_run` returns the frozen search spec in `resolved_spec.search` rather than manifest hashes. After success, `read_artifact` reads `summary.json`, `orders.csv`, `equity.json`, `manifest.json`, or `search.json` when present. Files larger than 1 MiB return the first 1 MiB of text followed by a line containing `{"truncated": true}`. Open `report.html` using the URL returned in `get_run`’s artifact map; reading an available HTML report through MCP returns a structured 415 error. Shared-mode artifact URLs require the account credentials.

HTTP failures and malformed JSON responses return an `error` object containing the HTTP `status` and API `detail`. A `null` status indicates a connection failure, an unusable artifact URL, or a refused plain-HTTP credential configuration on a non-loopback host. The MCP server sends requests to the configured API, which enforces project access and quotas and uses its worker to execute runs.
