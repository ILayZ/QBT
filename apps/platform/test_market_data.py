"""Verify fixture-backed Binance imports, provenance and offline runs."""

import hashlib
import http.client
import io
import json
import os
import subprocess
import tempfile
from collections import deque
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch
from urllib.error import URLError
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest

from market_data import (
    HOUR_MS,
    MAX_PAGES,
    MAX_RETRY_AFTER_SECONDS,
    BinanceSpotKlines,
    ImportFailed,
    iso_timestamp,
    last_closed_hour_ms,
    retry_after,
    to_csv,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "binance"
BINARY = Path(os.environ.get("QBT_BINARY", "target/release/qbt")).resolve()
START = 1704067200000
END = START + 24 * HOUR_MS
PROJECT = "00000000-0000-0000-0000-000000000001"
PAGE_1 = (200, {}, (FIXTURES / "page1.json").read_bytes())
PAGE_2 = (200, {}, (FIXTURES / "page2.json").read_bytes())
EMPTY_PAGE = (200, {}, b"[]")
PAGES = (PAGE_1, PAGE_2, EMPTY_PAGE)
UNAVAILABLE = (503, {}, b"")


class FakeTransport:
    def __init__(self, responses):
        self.responses = deque(responses)
        self.urls = []

    def __call__(self, url):
        self.urls.append(url)
        response = self.responses.popleft()
        if isinstance(response, Exception):
            raise response
        return response


def assert_fetch_failed(adapter, message):
    try:
        adapter.fetch("BTCUSDT", "1h", START, END)
    except ImportFailed as exc:
        assert message in str(exc), exc
    else:
        raise AssertionError("Expected an import failure")


def verify_adapter():
    sleeps = []
    transport = FakeTransport(PAGES)
    candles = BinanceSpotKlines(transport, sleeps.append).fetch("BTCUSDT", "1h", START, END)
    assert [candle.open_time_ms for candle in candles] == [START + i * HOUR_MS for i in range(5)]
    assert len(transport.urls) == 3 and sleeps == []
    for url, cursor in zip(transport.urls, (START, START + 3 * HOUR_MS, START + 5 * HOUR_MS), strict=True):
        assert url.split("?", 1)[0] == BinanceSpotKlines.base_url
        assert parse_qs(urlsplit(url).query) == {
            "symbol": ["BTCUSDT"], "interval": ["1h"], "startTime": [str(cursor)],
            "endTime": [str(END - 1)], "limit": ["1000"],
        }

    conflict = (200, {}, (FIXTURES / "conflict.json").read_bytes())
    assert_fetch_failed(BinanceSpotKlines(FakeTransport([PAGE_1, conflict]), sleeps.append),
                        "conflicting candle at 2024-01-01T02:00:00Z")

    transport = FakeTransport([(429, {"Retry-After": "7"}, b""), *PAGES])
    assert BinanceSpotKlines(transport, sleeps.append).fetch("BTCUSDT", "1h", START, END) == candles
    assert sleeps == [7] and transport.urls[0] == transport.urls[1]

    sleeps.clear()
    transport = FakeTransport([UNAVAILABLE] * 6)
    assert_fetch_failed(BinanceSpotKlines(transport, sleeps.append), "HTTP 503")
    assert sleeps == [1, 2, 4, 8, 16] and len(transport.urls) == 6

    sleeps.clear()
    transport = FakeTransport([(400, {}, b"")])
    assert_fetch_failed(BinanceSpotKlines(transport, sleeps.append), "HTTP 400")
    assert sleeps == [] and len(transport.urls) == 1

    sleeps.clear()
    transport = FakeTransport([(418, {}, b""), PAGE_1, URLError("lost connection"), PAGE_2])
    adapter = BinanceSpotKlines(transport, sleeps.append, max_retries=1)
    assert adapter.fetch("BTCUSDT", "1h", START, START + 4 * HOUR_MS) == candles[:4]
    assert sleeps == [1, 1]

    sleeps.clear()
    transport = FakeTransport([
        TimeoutError("read timed out"),
        http.client.IncompleteRead(b"partial"),
        *PAGES,
    ])
    assert BinanceSpotKlines(transport, sleeps.append, max_retries=2).fetch("BTCUSDT", "1h", START, END) == candles
    assert sleeps == [1, 2]

    sleeps.clear()
    transport = FakeTransport([http.client.IncompleteRead(b"partial")] * 2)
    assert_fetch_failed(BinanceSpotKlines(transport, sleeps.append, max_retries=1), "IncompleteRead")
    assert sleeps == [1] and len(transport.urls) == 2

    sleeps.clear()
    transport = FakeTransport([TimeoutError("timed out")] * 2)
    assert_fetch_failed(BinanceSpotKlines(transport, sleeps.append, max_retries=1), "timed out")
    assert sleeps == [1] and len(transport.urls) == 2

    assert retry_after({"Retry-After": "9999"}) == MAX_RETRY_AFTER_SECONDS
    assert retry_after({"Retry-After": "-5"}) == 0
    assert retry_after({"Retry-After": "7"}) == 7
    assert retry_after({"Retry-After": "invalid"}) == 1
    assert retry_after({"Retry-After": "nan"}) == 1

    sleeps.clear()
    transport = FakeTransport([(429, {"Retry-After": "3600"}, b""), *PAGES])
    assert BinanceSpotKlines(transport, sleeps.append).fetch("BTCUSDT", "1h", START, END) == candles
    assert sleeps == [MAX_RETRY_AFTER_SECONDS]

    sleeps.clear()
    transport = FakeTransport([PAGE_1] * 10)
    assert_fetch_failed(BinanceSpotKlines(transport, sleeps.append), "stalled")
    assert len(transport.urls) == 2

    advancing_calls = []

    def advancing_pages(url):
        advancing_calls.append(url)
        cursor = int(parse_qs(urlsplit(url).query)["startTime"][0])
        return 200, {}, json.dumps([[cursor, "1", "2", "1", "2", "10"]]).encode()

    try:
        BinanceSpotKlines(advancing_pages, sleeps.append).fetch(
            "BTCUSDT", "1h", START, START + (MAX_PAGES + 1) * HOUR_MS
        )
    except ImportFailed as exc:
        assert f"exceeded {MAX_PAGES} pages" in str(exc), exc
    else:
        raise AssertionError("Expected pagination limit failure")
    assert len(advancing_calls) == MAX_PAGES

    def fail_transport(url):
        raise AssertionError(f"Unexpected network request: {url}")

    for bad_start, bad_end in ((START + 60_000, END), (START, END + 1000)):
        try:
            BinanceSpotKlines(fail_transport).fetch("BTCUSDT", "1h", bad_start, bad_end)
        except ValueError as exc:
            assert "hour-aligned" in str(exc), exc
        else:
            raise AssertionError("Expected hour-alignment validation error")

    now_ms = START + 3 * HOUR_MS + 1234
    assert last_closed_hour_ms(now_ms) == START + 3 * HOUR_MS
    assert BinanceSpotKlines(FakeTransport([PAGE_1])).fetch(
        "BTCUSDT", "1h", START, START + 3 * HOUR_MS, now_ms=now_ms
    ) == candles[:3]
    try:
        BinanceSpotKlines(fail_transport).fetch("BTCUSDT", "1h", START, START + 4 * HOUR_MS, now_ms=now_ms)
    except ValueError as exc:
        assert "last closed UTC hour" in str(exc), exc
    else:
        raise AssertionError("Expected unclosed-hour validation error")

    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "candles.csv"
        content = to_csv(candles)
        assert content.startswith(b"timestamp,open,high,low,close,volume\n")
        assert b"\r" not in content
        assert content.splitlines()[1].decode().split(",")[1:] == json.loads(PAGE_1[2])[0][1:6]
        path.write_bytes(content)
        inspection = json.loads(subprocess.check_output([BINARY, "inspect-dataset", "--input", path], timeout=30))
        assert inspection == {
            "schema_version": 1, "timeframe": "1h", "row_count": 5,
            "start": "2024-01-01T00:00:00Z", "end": "2024-01-01T04:00:00Z",
        }
    print("Verified pagination, overlap checks, retries and CSV validation")
    return content


@contextmanager
def isolated_database():
    import psycopg
    from psycopg import sql
    from psycopg.conninfo import make_conninfo

    from shared import initialize

    dsn = os.environ["DATABASE_URL"]
    name = "qbt_market_data_test_" + uuid4().hex
    with psycopg.connect(dsn, autocommit=True) as control:
        control.execute(sql.SQL("CREATE DATABASE {} TEMPLATE template0").format(sql.Identifier(name)))
        try:
            with patch.dict(os.environ, {"DATABASE_URL": make_conninfo(dsn, dbname=name),
                                         "QBT_SHARED_ACCESS": "0", "QBT_OBJECT_BUCKET": ""}):
                initialize()
                yield
        finally:
            control.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))


def run_import(responses, end=END):
    from manage_market_data import main

    adapter = BinanceSpotKlines(FakeTransport(responses), lambda delay: None)
    args = ["import", "--project", PROJECT, "--symbol", "BTCUSDT", "--interval", "1h",
            "--start", iso_timestamp(START), "--end", iso_timestamp(end),
            "--dataset-symbol", "BTC", "--quote-currency", "USDT"]
    output = io.StringIO()
    with patch("manage_market_data.BinanceSpotKlines", return_value=adapter), redirect_stdout(output):
        main(args)
    return json.loads(output.getvalue())


def assert_import_failed(responses, message, end=END):
    errors = io.StringIO()
    with redirect_stderr(errors):
        try:
            run_import(responses, end)
        except SystemExit as exc:
            assert exc.code == 1 and message in errors.getvalue(), errors.getvalue()
        else:
            raise AssertionError("Expected the import command to fail")


def verify_storage(content):
    from datasets import store_dataset
    from object_storage import read_content
    from shared import connect, project_quotas

    with isolated_database():
        first = run_import(PAGES)
        second = run_import(PAGES)
        dataset_id = hashlib.sha256(content).hexdigest()
        assert first == second and first["id"] == dataset_id
        assert first["source"] == {
            "adapter": "binance-spot-klines", "adapter_version": 1, "symbol": "BTCUSDT", "interval": "1h",
            "request_start": "2024-01-01T00:00:00Z", "request_end": "2024-01-02T00:00:00Z",
            "first": "2024-01-01T00:00:00Z", "last": "2024-01-01T04:00:00Z", "rows": 5, "sha256": dataset_id,
        }
        assert run_import(PAGES, end=END + HOUR_MS) == first
        assert store_dataset(PROJECT, content, "csv", None, None, project_quotas(False)) == first

        with connect() as db:
            rows = db.execute("SELECT * FROM qbt_datasets WHERE project_id = %s", (PROJECT,)).fetchall()
        assert len(rows) == 1 and rows[0]["source"] == first["source"]

        def unexpected_request(url):
            raise AssertionError(f"Unexpected network request: {url}")

        offline = BinanceSpotKlines(unexpected_request)
        with patch("manage_market_data.BinanceSpotKlines", return_value=offline), tempfile.TemporaryDirectory() as tmp:
            stored = read_content(rows[0], "csv")
            assert stored == content
            path = Path(tmp) / "candles.csv"
            path.write_bytes(stored)
            subprocess.run([BINARY, "run", "--input", path, "--strategy", "DCA"], cwd=tmp, check=True, timeout=30)

        assert_import_failed([PAGE_1, *([UNAVAILABLE] * 6)], "HTTP 503")
        with patch.dict(os.environ, {"QBT_MAX_DATASETS_PER_PROJECT": "1"}):
            assert_import_failed([PAGE_1], "QBT_MAX_DATASETS_PER_PROJECT=1", end=START + 3 * HOUR_MS)
        with connect() as db:
            assert db.execute("SELECT * FROM qbt_datasets WHERE project_id = %s", (PROJECT,)).fetchall() == rows
    print("Verified idempotent imports, stored provenance, offline runs and failed import rollback")


def verify_cli_validation():
    from manage_market_data import main as import_main

    start_time, end_time = iso_timestamp(START), iso_timestamp(END)

    def cli_args(*, start=start_time, end=end_time,
                 dataset_symbol="BTC", quote_currency="USDT"):
        return [
            "import", "--project", PROJECT, "--symbol", "BTCUSDT", "--interval", "1h",
            "--start", start, "--end", end,
            f"--dataset-symbol={dataset_symbol}", f"--quote-currency={quote_currency}",
        ]

    def assert_cli_exit(argv, code, message, *, now_ms=None):
        errors = io.StringIO()
        with redirect_stderr(errors):
            try:
                import_main(argv, now_ms=now_ms)
            except SystemExit as exc:
                assert exc.code == code and message in errors.getvalue(), (exc.code, errors.getvalue())
            else:
                raise AssertionError("Expected CLI command to fail")

    def fail_if_called(*_args, **_kwargs):
        raise AssertionError("Should have failed validation before DB or Binance call")

    with patch("manage_market_data.initialize_runtime", side_effect=fail_if_called), \
            patch("manage_market_data.BinanceSpotKlines", side_effect=fail_if_called):
        assert_cli_exit(cli_args(start="2024-01-01T00:30:00Z"), 2, "hour-aligned")
        assert_cli_exit(cli_args(end="2024-01-02T00:00:01Z"), 2, "hour-aligned")
        assert_cli_exit(
            cli_args(end=iso_timestamp(START + 4 * HOUR_MS)),
            1,
            "last closed UTC hour",
            now_ms=START + 3 * HOUR_MS + 1234,
        )
        for bad in ("", "-BTC", "bad symbol!", "../BTC", "A" * 65, "BTC\n"):
            assert_cli_exit(cli_args(dataset_symbol=bad), 1, "Invalid --dataset-symbol")
            assert_cli_exit(cli_args(quote_currency=bad), 1, "Invalid --quote-currency")

    @contextmanager
    def fake_connect(row):
        class FakeCursor:
            def fetchone(self):
                return row

        class FakeDB:
            def execute(self, *_args, **_kwargs):
                return FakeCursor()

        yield FakeDB()

    with patch("manage_market_data.initialize_runtime"), \
            patch("manage_market_data.connect", return_value=fake_connect(None)), \
            patch("manage_market_data.BinanceSpotKlines", side_effect=fail_if_called):
        assert_cli_exit(cli_args(), 1, "Unknown project")

    adapter = BinanceSpotKlines(FakeTransport(PAGES), lambda _delay: None)
    with patch("manage_market_data.initialize_runtime"), \
            patch("manage_market_data.connect", return_value=fake_connect((1,))), \
            patch("manage_market_data.BinanceSpotKlines", return_value=adapter), \
            patch("manage_market_data.MAX_DATASET_BYTES", 100):
        assert_cli_exit(cli_args(), 1, "Dataset exceeds 8 MiB")

    print("Verified CLI time-range, label, project preflight and size-cap validation")


def test_market_data_adapter_and_cli():
    verify_adapter()
    verify_cli_validation()


@pytest.mark.db
def test_market_data_storage():
    verify_storage(verify_adapter())


if __name__ == "__main__":
    csv_content = verify_adapter()
    verify_cli_validation()
    if os.environ.get("DATABASE_URL"):
        verify_storage(csv_content)
    else:
        print("DATABASE_URL is unset. Skipping database checks.")
