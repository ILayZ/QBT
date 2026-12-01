import base64
import json
from uuid import UUID

import httpx

from qbt_client import Client, QBTError, RunFailed, Timeout, UnsupportedServer


def raises(expected, action):
    try:
        action()
    except expected as error:
        return error
    raise AssertionError(f"Expected {expected.__name__}")


def test_timeout():
    now = [0.0]

    def sleep(seconds):
        now[0] += seconds

    transport = httpx.MockTransport(lambda _: httpx.Response(200, json={"state": "running"}))
    with Client(transport=transport, sleep=sleep, clock=lambda: now[0]) as client:
        raises(Timeout, lambda: client.wait("run", timeout=1, poll=2))
    assert now == [1.0]


def test_retry():
    requests, delays = [], []

    def respond(request):
        requests.append(request)
        if len(requests) == 1:
            raise httpx.ConnectError("interrupted", request=request)
        if len(requests) == 2:
            return httpx.Response(503)
        return httpx.Response(202, json={"id": "run", "state": "queued"})

    with Client(transport=httpx.MockTransport(respond), sleep=delays.append) as client:
        run = client.submit_run("dataset", {"strategy": "all"},
                                windows={"train_months": 1}, origin_run_id="source")
    assert len(requests) == 3 and delays == [0.5, 1.0]
    key = run["idempotency_key"]
    assert str(UUID(key)) == key
    assert all(request.headers["Idempotency-Key"] == key for request in requests)
    assert all(json.loads(request.content) == {
        "dataset": "dataset", "options": {"strategy": "all"},
        "windows": {"train_months": 1}, "origin_run_id": "source",
    } for request in requests)


def test_failures():
    requests = []
    for status in (409, 422):
        def respond(request):
            requests.append(request)
            return httpx.Response(status, json={"detail": "rejected"})

        with Client(transport=httpx.MockTransport(respond)) as client:
            error = raises(QBTError, lambda: client.submit_run("dataset"))
        assert error.status == status and error.detail == "rejected"
    assert len(requests) == 2

    for state in ("failed", "cancelled"):
        run = {"state": state, "error": "engine stopped", "error_class": "engine_error"}
        transport = httpx.MockTransport(lambda _: httpx.Response(200, json=run))
        with Client(transport=transport) as client:
            error = raises(RunFailed, lambda: client.wait("run"))
        assert error.error_class == "engine_error" and error.run == run

    def repeat(request):
        requests.append(request)
        return httpx.Response(503, text="unavailable")

    with Client(transport=httpx.MockTransport(repeat)) as client:
        assert raises(QBTError, lambda: client.repeat("run")).detail == "unavailable"
    assert len(requests) == 3


def test_versions():
    def respond(request):
        key = "strategy_catalog" if request.url.path.endswith("run-options") else "resolved_spec"
        return httpx.Response(200, json={key: {"version": 2}})

    with Client(transport=httpx.MockTransport(respond)) as client:
        raises(UnsupportedServer, client.run_options)
        raises(UnsupportedServer, lambda: client.get_run("run"))


def test_shared(tmp):
    requests = []

    def respond(request):
        requests.append(request)
        assert request.headers["Authorization"] == "Basic " + base64.b64encode(b"account:token").decode()
        if request.url.path.endswith("run-options"):
            assert "project" not in request.url.params
            return httpx.Response(200, json={"strategy_catalog": {"version": 1}})
        assert request.url.params["project"] == "project"
        assert ("X-QBT-Request" in request.headers) == (request.method == "POST")
        if request.url.path.endswith("datasets"):
            assert request.headers["Content-Type"] == "application/vnd.apache.parquet"
            assert request.url.params["symbol"] == "BTC"
            assert request.url.params["quote_currency"] == "USD"
            assert request.content == b"parquet"
        if "/artifacts/" in request.url.path:
            return httpx.Response(200, content=b"report")
        return httpx.Response(200, json={"id": "id", "state": "succeeded", "resolved_spec": None})

    with Client(account_id="account", token="token", project="project",
                transport=httpx.MockTransport(respond)) as client:
        assert client.run_options() == client.run_options()
        raises(ValueError, lambda: client.upload_dataset(b"parquet"))
        data = tmp / "hourly.PARQUET"
        data.write_bytes(b"parquet")
        client.upload_dataset(data, symbol="BTC", quote_currency="USD")
        assert client.submit_run("dataset", idempotency_key="my-key")["idempotency_key"] == "my-key"
        assert requests[-1].headers["Idempotency-Key"] == "my-key"
        client.get_run("run")
        client.cancel("run")
        client.repeat("run")
        output = tmp / "report.html"
        assert client.download_artifact("run", "report.html", output) == output.read_bytes() == b"report"
    assert len(requests) == 7


if __name__ == "__main__":
    from pathlib import Path
    from tempfile import TemporaryDirectory

    test_timeout()
    test_retry()
    test_failures()
    test_versions()
    with TemporaryDirectory() as directory:
        test_shared(Path(directory))
    print("Python SDK mock checks passed")
