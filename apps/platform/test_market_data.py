"""Verify fixture-backed Binance imports, provenance and offline runs."""

import hashlib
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

from market_data import BinanceSpotKlines, HOUR_MS, ImportFailed, iso_timestamp, to_csv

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
        if isinstance(response, URLError):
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
    for url, cursor in zip(transport.urls, (START, START + 3 * HOUR_MS, START + 5 * HOUR_MS)):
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

    transport = FakeTransport([(418, {}, b""), PAGE_1, URLError("lost connection"), PAGE_2])
    adapter = BinanceSpotKlines(transport, sleeps.append, max_retries=1)
    assert adapter.fetch("BTCUSDT", "1h", START, START + 4 * HOUR_MS) == candles[:4]
    assert sleeps == [1, 1]

    transport = FakeTransport([PAGE_1] * 1000)
    assert_fetch_failed(BinanceSpotKlines(transport, sleeps.append), "exceeded 1000 pages")
    assert len(transport.urls) == 1000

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
    from api import store_dataset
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


if __name__ == "__main__":
    csv_content = verify_adapter()
    if os.environ.get("DATABASE_URL"):
        verify_storage(csv_content)
    else:
        print("DATABASE_URL is unset. Skipping database checks.")
