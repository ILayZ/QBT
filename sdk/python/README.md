# QBT Python client

Install from the repository root with Python 3.11 or later:

```sh
python -m pip install -e sdk/python
docker compose up --build --wait
python sdk/python/examples/compare.py
```

The example writes an HTML report, order ledger and replay manifest into `out/`.
A local client needs no credentials:

```python
from qbt_client import Client

with Client() as client:
    dataset = client.upload_dataset("data/sample_btc_1h.csv", symbol="BTC", quote_currency="USD")
    run = client.submit_run(dataset["id"], {"strategy": "MomentumSMA"})
    client.wait(run["id"])
    client.download_artifact(run["id"], "report.html", "report.html")
```

For shared mode, pass the account ID, token and project ID. This SDK example reads the project from `QBT_PROJECT_ID`. The MCP server reads `QBT_PROJECT`.

```python
import os

from qbt_client import Client

with Client("https://qbt.example", account_id=os.environ["QBT_ACCOUNT_ID"],
            token=os.environ["QBT_TOKEN"], project=os.environ["QBT_PROJECT_ID"]) as client:
    print(client.run_options()["strategy_catalog"]["version"])
```

The client uses Basic authentication, selects the project for dataset and run
requests, and includes the required write header. Authenticated connections
require HTTPS unless the URL is loopback HTTP (`localhost`, `127.0.0.1`, or
`[::1]`). Authenticated loopback HTTP ignores environment proxies. For an
explicitly trusted legacy setup only, `allow_insecure=True` allows non-loopback
HTTP and sends credentials in cleartext. The opt-in does not allow other URL
schemes or relative URLs for authenticated requests. Prefer HTTPS. Unauthenticated local
quickstarts are unchanged. For raw dataset bytes, pass `format="csv"` or
`format="parquet"`.

Submissions generate an idempotency key before the first request and return it
along with the run ID and state. The same key is used for automatic retries. To
resume after an ambiguous failure across calls or process restarts, generate and
save your own key beforehand, then pass the same key with the same submission.
Retries use exponential backoff for transport failures and HTTP 429, 502, 503 or 504.
`repeat()` sends one request because each successful repeat creates a new run.

`QBTError` exposes `status` and `detail`. Polling raises `RunFailed` for a failed or
cancelled run and `Timeout` on expiry. An unsupported strategy catalog or
resolved specification version raises `UnsupportedServer`.
