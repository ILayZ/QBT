"""Download historical candles and normalize them into QBT's CSV format."""

import csv
import http.client
import io
import json
import math
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import urlopen

EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
MILLISECOND = timedelta(milliseconds=1)
HOUR_MS = 3_600_000
MAX_PAGES = 1000
MAX_RETRY_AFTER_SECONDS = 60.0


class ImportFailed(Exception):
    pass


@dataclass(frozen=True)
class Candle:
    open_time_ms: int
    open: str
    high: str
    low: str
    close: str
    volume: str


Transport = Callable[[str], tuple[int, dict[str, str], bytes]]


def urllib_transport(url: str) -> tuple[int, dict[str, str], bytes]:
    try:
        response = urlopen(url, timeout=30)
    except HTTPError as error:
        response = error
    with response:
        return response.code, dict(response.headers.items()), response.read()


def retry_after(headers: dict[str, str]) -> float:
    value = next((value for name, value in headers.items() if name.lower() == "retry-after"), "1")
    try:
        seconds = float(value)
    except ValueError:
        return 1.0
    if not math.isfinite(seconds):
        return 1.0
    return min(max(0.0, seconds), MAX_RETRY_AFTER_SECONDS)


def iso_timestamp(milliseconds: int) -> str:
    return (EPOCH + milliseconds * MILLISECOND).isoformat(timespec="seconds").replace("+00:00", "Z")


def last_closed_hour_ms(now_ms: int | None = None) -> int:
    if now_ms is None:
        now_ms = (datetime.now(UTC) - EPOCH) // MILLISECOND
    return (now_ms // HOUR_MS) * HOUR_MS


def validate_time_range(start_ms: int, end_ms: int, *, now_ms: int | None = None) -> None:
    if start_ms % HOUR_MS != 0 or end_ms % HOUR_MS != 0:
        raise ValueError("start and end must be exact hour-aligned UTC timestamps")
    cutoff = last_closed_hour_ms(now_ms)
    if end_ms > cutoff:
        raise ValueError(
            f"end ({iso_timestamp(end_ms)}) must not be after the last closed UTC hour ({iso_timestamp(cutoff)})"
        )


def parse_page(body: bytes) -> list[Candle]:
    try:
        rows = json.loads(body)
    except ValueError as exc:
        raise ImportFailed("Binance returned an invalid kline response") from exc
    if not isinstance(rows, list):
        raise ImportFailed("Binance returned an invalid kline response")
    candles = []
    for row in rows:
        if (not isinstance(row, list) or len(row) < 6 or type(row[0]) is not int
                or not all(isinstance(value, str) for value in row[1:6])):
            raise ImportFailed("Binance returned an invalid kline")
        candles.append(Candle(*row[:6]))
    return candles


class BinanceSpotKlines:
    id = "binance-spot-klines"
    version = 1
    base_url = "https://api.binance.com/api/v3/klines"
    page_limit = 1000

    def __init__(self, transport: Transport = urllib_transport, sleep=time.sleep, max_retries=5):
        if max_retries < 0:
            raise ValueError("max_retries must be non-negative")
        self.transport = transport
        self.sleep = sleep
        self.max_retries = max_retries

    def page_url(self, symbol, interval, start_ms, end_ms) -> str:
        query = urlencode({"symbol": symbol, "interval": interval, "startTime": start_ms,
                           "endTime": end_ms, "limit": self.page_limit})
        return f"{self.base_url}?{query}"

    def _fetch_page(self, url: str) -> list[Candle]:
        for attempt in range(self.max_retries + 1):
            delay = 2 ** attempt
            try:
                status, headers, body = self.transport(url)
            except (URLError, TimeoutError, ConnectionError, http.client.HTTPException) as exc:
                detail = exc.reason if isinstance(exc, URLError) else (str(exc) or type(exc).__name__)
                failure = f"Binance request failed: {detail}"
            else:
                if 200 <= status < 300:
                    return parse_page(body)
                failure = f"Binance request failed with HTTP {status}"
                if status in {429, 418}:
                    delay = retry_after(headers)
                elif not 500 <= status < 600:
                    raise ImportFailed(failure)
            if attempt < self.max_retries:
                self.sleep(delay)
        raise ImportFailed(failure)

    def fetch(self, symbol, interval, start_ms, end_ms, *, now_ms: int | None = None) -> list[Candle]:
        if interval != "1h":
            raise ValueError("Only 1h is supported until timeframes land")
        validate_time_range(start_ms, end_ms, now_ms=now_ms)
        if start_ms >= end_ms:
            return []

        candles = {}
        cursor = start_ms
        for _ in range(MAX_PAGES):
            # Binance treats endTime as inclusive.
            page = self._fetch_page(self.page_url(symbol, interval, cursor, end_ms - 1))
            if not page:
                break
            for candle in page:
                timestamp = candle.open_time_ms
                if candles.setdefault(timestamp, candle) != candle:
                    raise ImportFailed(f"conflicting candle at {iso_timestamp(timestamp)}")
            next_cursor = page[-1].open_time_ms + HOUR_MS
            if next_cursor <= cursor:
                raise ImportFailed(f"Binance pagination stalled at {iso_timestamp(cursor)}")
            cursor = next_cursor
            if cursor >= end_ms:
                break
        else:
            raise ImportFailed(f"Binance pagination exceeded {MAX_PAGES} pages")

        return [candles[timestamp] for timestamp in sorted(candles) if start_ms <= timestamp < end_ms]


def to_csv(candles: list[Candle]) -> bytes:
    output = io.StringIO()
    writer = csv.writer(output, lineterminator="\n")
    writer.writerow(("timestamp", "open", "high", "low", "close", "volume"))
    for candle in candles:
        writer.writerow((iso_timestamp(candle.open_time_ms), candle.open, candle.high, candle.low,
                         candle.close, candle.volume))
    return output.getvalue().encode("utf-8")
