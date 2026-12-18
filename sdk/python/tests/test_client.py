import base64
import json
from unittest.mock import patch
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
        def respond(request, status=status):
            requests.append(request)
            return httpx.Response(status, json={"detail": "rejected"})

        with Client(transport=httpx.MockTransport(respond)) as client:
            error = raises(QBTError, lambda: client.submit_run("dataset"))
        assert error.status == status and error.detail == "rejected"
    assert len(requests) == 2

    for state in ("failed", "cancelled"):
        run = {"state": state, "error": "engine stopped", "error_class": "engine_error"}
        transport = httpx.MockTransport(lambda _, run=run: httpx.Response(200, json=run))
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


def test_authenticated_transport_policy():
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json={"strategy_catalog": {"version": 1}})

    transport = httpx.MockTransport(respond)
    credentials = {"account_id": "test-account", "token": "test-fixture", "transport": transport}
    with patch("qbt_client.client.httpx.Client") as constructor:
        for url in (
            "http://example.test",
            "HTTP://LOCALHOST.EXAMPLE.TEST",
            "ws://example.test",
            "wss://example.test",
            "custom://example.test",
            "example.test",
            "https:/no-authority",
        ):
            error = raises(ValueError, lambda url=url: Client(url, **credentials))
            assert "HTTPS" in str(error) and "test-fixture" not in str(error)
        raises(ValueError, lambda: Client("http://example.test", **credentials, allow_insecure="false"))
        for url in (
            "http://test-account:test-fixture@example.test",
            "ws://test-account:test-fixture@example.test",
        ):
            error = raises(ValueError, lambda url=url: Client(url, transport=transport))
            assert "test-fixture" not in str(error)
        # The legacy opt-in permits HTTP, not arbitrary credentialed schemes.
        raises(ValueError, lambda: Client("custom://example.test", **credentials, allow_insecure=True))
        constructor.assert_not_called()

    http_client = httpx.Client
    with patch("qbt_client.client.httpx.Client", wraps=http_client) as constructor:
        for url in ("HTTP://LOCALHOST:8765", "http://127.0.0.1:8765", "http://[::1]:8765"):
            with Client(url, **credentials) as client:
                client.run_options()
            assert constructor.call_args.kwargs["trust_env"] is False
        with Client("HTTPS://EXAMPLE.TEST", **credentials) as client:
            client.run_options()
        assert constructor.call_args.kwargs["trust_env"] is True

    with Client("http://example.test", **credentials, allow_insecure=True) as client:
        client.run_options()
    assert len(requests) == 5
    assert all(request.headers["Authorization"].startswith("Basic ") for request in requests)

    with Client("http://example.test", transport=transport) as client:
        client.run_options()
    assert "Authorization" not in requests[-1].headers


def test_shared(tmp_path):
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
        data = tmp_path / "hourly.PARQUET"
        data.write_bytes(b"parquet")
        client.upload_dataset(data, symbol="BTC", quote_currency="USD")
        assert client.submit_run("dataset", idempotency_key="my-key")["idempotency_key"] == "my-key"
        assert requests[-1].headers["Idempotency-Key"] == "my-key"
        client.get_run("run")
        client.cancel("run")
        client.repeat("run")
        output = tmp_path / "report.html"
        assert client.download_artifact("run", "report.html", output) == output.read_bytes() == b"report"
    assert len(requests) == 7


def test_local_writes_send_write_header():
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(202, json={"id": "run", "state": "queued", "resolved_spec": None})

    with Client(transport=httpx.MockTransport(respond), retries=0) as client:
        client.submit_run("dataset")
        client.cancel("run")
        client.repeat("run")
        client.get_run("run")
    assert ["X-QBT-Request" in request.headers for request in requests] == [True, True, True, False]
    assert all("Authorization" not in request.headers for request in requests)


def test_upload_dataset_validation(tmp_path):
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(201, json={"id": "ds-1"})

    with Client(transport=httpx.MockTransport(respond)) as client:
        missing_txt = tmp_path / "does_not_exist.txt"
        raises(ValueError, lambda: client.upload_dataset(missing_txt))
        missing_csv = tmp_path / "does_not_exist.csv"
        raises(ValueError, lambda: client.upload_dataset(missing_csv, format="JSON"))
        assert requests == []

        client.upload_dataset(b"ts,close\n1,100\n", format="CSV")
        assert requests[-1].headers["Content-Type"] == "text/csv"
        assert requests[-1].content == b"ts,close\n1,100\n"

        csv_file = tmp_path / "bars.dat"
        csv_file.write_bytes(b"ts,close\n2,200\n")
        client.upload_dataset(csv_file, format="CSV")
        assert requests[-1].headers["Content-Type"] == "text/csv"
        assert requests[-1].content == b"ts,close\n2,200\n"
    assert len(requests) == 2


def test_fastapi_422_detail():
    payload = {
        "detail": [
            {"type": "missing", "loc": ["body", "dataset"], "msg": "Field required"},
            {"type": "greater_than", "loc": ["body", "options", "cash"], "msg": "Input should be greater than 0"},
        ]
    }
    transport = httpx.MockTransport(lambda _: httpx.Response(422, json=payload))
    with Client(transport=transport) as client:
        error = raises(QBTError, lambda: client.submit_run("dataset"))
    assert error.status == 422
    assert error.detail == (
        "body.dataset: Field required; "
        "body.options.cash: Input should be greater than 0"
    )

    no_loc_transport = httpx.MockTransport(
        lambda _: httpx.Response(422, json={"detail": [{"msg": "Invalid payload"}]})
    )
    with Client(transport=no_loc_transport) as client:
        error = raises(QBTError, lambda: client.submit_run("dataset"))
    assert error.status == 422
    assert error.detail == "Invalid payload"


def test_retry_after():
    responses = iter([
        httpx.Response(429, headers={"Retry-After": "3"}),
        httpx.Response(503, headers={"Retry-After": "2.5"}),
        httpx.Response(200, json={"id": "run", "state": "succeeded", "resolved_spec": None}),
    ])
    delays = []
    with Client(transport=httpx.MockTransport(lambda _: next(responses)),
                sleep=delays.append) as client:
        run = client.get_run("run")
    assert run["state"] == "succeeded"
    assert delays == [3.0, 2.5]

    clamped_responses = iter([
        httpx.Response(429, headers={"Retry-After": "120"}),
        httpx.Response(503, headers={"Retry-After": "-5"}),
        httpx.Response(429, headers={"Retry-After": "not-a-number"}),
        httpx.Response(200, json={"id": "run", "state": "succeeded", "resolved_spec": None}),
    ])
    delays = []
    with Client(transport=httpx.MockTransport(lambda _: next(clamped_responses)),
                retries=3, backoff=0.5, sleep=delays.append) as client:
        run = client.get_run("run")
    assert run["state"] == "succeeded"
    assert delays == [60.0, 0.0, 2.0]

    now = [0.0]
    delays = []

    def sleep(seconds):
        delays.append(seconds)
        now[0] += seconds

    transport = httpx.MockTransport(lambda _: httpx.Response(429, headers={"Retry-After": "30"}))
    with Client(transport=transport, sleep=sleep, clock=lambda: now[0]) as client:
        raises(Timeout, lambda: client.wait("run", timeout=2, poll=1))
    assert delays == [2.0]
    assert now == [2.0]


if __name__ == "__main__":
    from pathlib import Path
    from tempfile import TemporaryDirectory

    test_timeout()
    test_retry()
    test_failures()
    test_versions()
    test_authenticated_transport_policy()
    test_fastapi_422_detail()
    test_retry_after()
    test_local_writes_send_write_header()
    with TemporaryDirectory() as directory:
        tmp = Path(directory)
        test_shared(tmp)
        test_upload_dataset_validation(tmp)
    print("Python SDK mock checks passed")
