"""One scheduled Agent Lab tick: a finalized hourly BTC/USD bar, never an order."""

import argparse
import http.client
import os
import sqlite3
import threading
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from queue import Empty, Queue

from . import lab_collector as collector
from . import lab_forward as forward
from . import model_gateway as gateway
from .lab import read_input
from .paper import InvalidInput, decimal_text, hash_bytes, json_bytes, load_json, parse_decimal

HOUR = 3600
SYMBOL = "BTC/USD"
KRAKEN_FEED = "kraken:spot:btc-usd:1h:v1"
FIXTURE_FEED = "fixture:spot:btc-usd:1h:v1"
FIXTURE_MODEL = "fixture-2030-01-01"
HOST = "api.kraken.com"
PATH = "/0/public/OHLC?pair=XBTUSD&interval=60"
PAIR_KEYS = {"XXBTZUSD", "XBTUSD"}
RETRYABLE_ERRORS = frozenset({"EAPI:Rate limit exceeded", "EService:Unavailable", "EService:Busy"})
MAX_RESPONSE = 262_144
TRY_LIMIT = 3
FEED_TIMEOUT = 5.0
RETRY_DELAY = 1.0

FeedTransport = Callable[[int, float], gateway.HttpResponse]


class FeedError(Exception):
    """Fixed diagnostic only; never carry upstream bodies or exception strings."""

    def __init__(self, reason: str, *, retryable: bool = False):
        super().__init__(reason)
        self.reason = reason
        self.retryable = retryable


def _get(open_epoch: int, timeout: float) -> gateway.HttpResponse:
    """Direct public TLS; ignores proxy env, never follows redirects or sends secrets."""
    result = Queue(maxsize=1)

    def request():
        conn = http.client.HTTPSConnection(HOST, timeout=timeout)
        try:
            # One earlier boundary supports providers interpreting 'since' exclusively.
            conn.request("GET", f"{PATH}&since={max(0, open_epoch - HOUR)}",
                         headers={"Accept": "application/json", "Accept-Encoding": "identity"})
            reply = conn.getresponse()
            result.put(gateway.HttpResponse(reply.status, reply.read(MAX_RESPONSE + 1) if reply.status == 200 else b""))
        except (OSError, http.client.HTTPException):
            result.put(FeedError("transport_error", retryable=True))
        finally:
            conn.close()

    threading.Thread(target=request, daemon=True).start()
    try:
        # Socket timeouts alone do not bound DNS or a peer's slow trickle. If
        # this request is still in flight, don't start another within this tick.
        response = result.get(timeout=timeout)
    except Empty:
        raise FeedError("transport_deadline") from None
    if isinstance(response, FeedError):
        raise response
    return response


def _observation(response: gateway.HttpResponse, opening: datetime, closing: datetime, feed_id: str) -> dict:
    if response.status == 429 or 500 <= response.status <= 599:
        raise FeedError("upstream_unavailable", retryable=True)
    if response.status != 200:
        raise FeedError("unexpected_http_status")
    if len(response.body) > MAX_RESPONSE:
        raise FeedError("oversized_response")
    try:
        payload = load_json(response.body.decode("utf-8"))
        if not isinstance(payload, dict) or set(payload) not in ({"error"}, {"error", "result"}):
            raise FeedError("invalid_payload")
        errors = payload["error"]
        if not isinstance(errors, list) or not all(isinstance(item, str) for item in errors):
            raise FeedError("invalid_payload")
        if errors:
            retryable = all(item in RETRYABLE_ERRORS for item in errors)
            raise FeedError("upstream_unavailable" if retryable else "upstream_error", retryable=retryable)
        content = payload.get("result")
        if not isinstance(content, dict) or type(content.get("last")) is not int:
            raise FeedError("invalid_payload")
        keys = set(content) - {"last"}
        if len(keys) != 1 or not keys <= PAIR_KEYS:
            raise FeedError("wrong_pair")
        rows = content[next(iter(keys))]
        if not isinstance(rows, list) or not 1 <= len(rows) <= 720:
            raise FeedError("invalid_payload")
        prev = -1
        for row in rows:
            if (not isinstance(row, list) or len(row) != 8 or type(row[0]) is not int
                    or row[0] <= prev or row[0] % HOUR):
                raise FeedError("invalid_bar_sequence")
            prev = row[0]
        if rows[-1][0] > int(closing.timestamp()):
            # A later current row means the fetched snapshot is outside this slot's receipt window.
            raise FeedError("future_snapshot")
        # Kraken documents the final row as unfinished. A response where the
        # expected row is still last is not proof of finalization.
        match = next((row for row in rows[:-1] if row[0] == int(opening.timestamp())), None)
        if match is None:
            raise FeedError("awaiting_exact_finalized_bar", retryable=True)
        prices = {field: decimal_text(parse_decimal(match[index], field, positive=True))
                  for field, index in (("open", 1), ("close", 4))}
    except (ValueError, RecursionError):
        raise FeedError("invalid_payload") from None
    return {"feed_id": feed_id, "symbol": SYMBOL, "bar_open": forward._stamp(opening),
            "bar_close": forward._stamp(closing), **prices}


def _fixture_get(open_epoch: int, _timeout: float) -> gateway.HttpResponse:
    # Vary prices deterministically; the unfinished row must never reach the model.
    price = 101 + (open_epoch // HOUR * 13) % 31
    rows = [[open_epoch, str(price), str(price + 2), str(price - 2), str(price + 1),
             str(price), "0", 0], [open_epoch + HOUR, "999", "999", "999", "999", "999", "0", 0]]
    return gateway.HttpResponse(200, json_bytes({"error": [], "result": {"XXBTZUSD": rows, "last": open_epoch}}))


def _fixture_model(*_args) -> gateway.HttpResponse:
    return gateway.HttpResponse(200, json_bytes({
        "model": FIXTURE_MODEL, "usage": {"prompt_tokens": 1, "completion_tokens": 1},
        "choices": [{"finish_reason": "stop", "message": {"content": '{"action":"buy"}'}}],
    }))


def _next(path: Path) -> tuple[dict, str, int, str | None]:
    """Obtain the pending slot and attempt state in one SQLite read snapshot."""
    with forward._connect(path) as conn:
        conn.execute("BEGIN")
        seal, origin = forward._get_registration(conn)
        collector._config(conn)
        slot = conn.execute("SELECT COALESCE(MAX(slot)+1,0) FROM capture").fetchone()[0]
        row = conn.execute("SELECT receipt FROM collector_attempt WHERE slot=?", (slot,)).fetchone()
        prior = None
        if row is not None:
            receipt = load_json(row[0].decode("ascii"))
            state = receipt["state"]
            if state == "reserved":
                prior = "model_reserved"
            elif state == "failed":
                prior = "slot_expired" if receipt.get("failure") == "expired" else "model_failed"
            else:
                raise InvalidInput("inconsistent attempt state for next capture slot")
    return seal["plan"], origin, slot, prior


def tick(
    path: Path, prompt: bytes, api_key: str = "", *, fixture: bool = False,
    feed_transport: FeedTransport | None = None, model_transport: gateway.Transport | None = None,
    clock: Callable[[], datetime] = forward._now, sleep: Callable[[float], None] = time.sleep,
) -> dict:
    """Resume only the journal's next slot; emitted statuses contain no secrets."""
    plan, origin, slot, prior = _next(path)
    feed_id = FIXTURE_FEED if fixture else KRAKEN_FEED
    start = forward._parse_stamp(plan["start"])
    if (plan["feed_id"] != feed_id or plan["gate"]["lab_spec"]["symbol"] != SYMBOL
            or plan["bar_seconds"] != HOUR or int(start.timestamp()) % HOUR):
        raise InvalidInput("runner requires its pinned BTC/USD hourly feed and UTC hour alignment")
    if fixture != (plan["model_id"] == FIXTURE_MODEL):
        raise InvalidInput("fixture mode requires the fixture-only model; live mode must not use it")
    if hash_bytes(prompt) != plan["prompt_sha256"]:
        raise InvalidInput("prompt differs from registration")
    base = {"registration_sha256": origin, "slot": slot}
    if slot == forward._bar_size(plan):
        return {**base, "outcome": "complete"}
    opening, closing, deadline = forward._bounds(plan, slot)
    base["bar_open"] = forward._stamp(opening)

    def advanced_outcome() -> str | None:
        # Feed I/O is outside SQLite; another tick may have acted meanwhile.
        _, _, current_slot, current_prior = _next(path)
        return "already_captured" if current_slot > slot else current_prior

    def feed_outcome(outcome: str, **diagnostics) -> dict:
        if current := advanced_outcome():
            return {**base, "outcome": current}
        return {**base, "outcome": outcome, **diagnostics}

    now = forward._clock_utc(clock)
    if prior:
        return {**base, "outcome": prior}
    if now >= deadline:
        return feed_outcome("slot_expired")
    if now < closing:
        return {**base, "outcome": "waiting_for_close"}
    if not fixture and not api_key:
        raise InvalidInput("model credential is missing")

    get = feed_transport or (_fixture_get if fixture else _get)
    if fixture and model_transport is None:
        model_transport = _fixture_model
    model_transport = model_transport or gateway._https_post
    reason = "receipt_window_closed"
    for attempt in range(1, TRY_LIMIT + 1):
        now = forward._clock_utc(clock)
        remaining = (deadline - now).total_seconds()
        if remaining <= 0:
            return feed_outcome("slot_expired", feed_attempts=attempt - 1, feed_reason=reason)
        if now < closing:
            return feed_outcome("feed_unavailable", feed_attempts=attempt - 1, feed_reason="clock_regressed")
        try:
            reply = get(int(opening.timestamp()), min(FEED_TIMEOUT, remaining))
            packet = _observation(reply, opening, closing, feed_id)
        except (OSError, http.client.HTTPException):
            reason, retryable = "transport_error", True
        except FeedError as error:
            reason, retryable = error.reason, error.retryable
        else:
            now = forward._clock_utc(clock)
            if now >= deadline:
                return feed_outcome("slot_expired", feed_attempts=attempt)
            if now < closing:
                return feed_outcome("feed_unavailable", feed_attempts=attempt, feed_reason="clock_regressed")
            try:
                receipt = collector.collect(path, packet, prompt, "offline-fixture" if fixture else api_key,
                                            clock=clock, transport=model_transport)
            except forward.SlotExpired:
                return feed_outcome("slot_expired", feed_attempts=attempt)
            except InvalidInput:
                # The collector atomically claims the model attempt. Never
                # invoke a second attempt after a scheduler race.
                if current := advanced_outcome():
                    return {**base, "outcome": current}
                raise
            if receipt["state"] == "failed":
                reason = receipt["failure"]
                return {**base, "outcome": "slot_expired" if reason == "expired" else "model_failed",
                        "feed_attempts": attempt, "model_reason": reason}
            return {**base, "outcome": "captured", "feed_attempts": attempt,
                    "record_sha256": receipt["record_sha256"]}
        remaining = (deadline - forward._clock_utc(clock)).total_seconds()
        if remaining <= 0:
            return feed_outcome("slot_expired", feed_attempts=attempt, feed_reason=reason)
        if not retryable or attempt == TRY_LIMIT or remaining <= RETRY_DELAY:
            return feed_outcome("feed_unavailable", feed_attempts=attempt, feed_reason=reason)
        sleep(RETRY_DELAY)
    raise AssertionError("bounded feed loop did not produce an outcome")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--journal", type=Path, required=True)
    parser.add_argument("--prompt", type=Path, required=True)
    parser.add_argument("--mode", choices=("fixture", "kraken"), required=True)
    args = parser.parse_args()
    try:
        prompt = read_input(args.prompt, max_bytes=collector.MAX_PROMPT_BYTES)
        fixture = args.mode == "fixture"
        result = tick(args.journal, prompt, "" if fixture else os.environ.get("QBT_LAB_MODEL_API_KEY", ""),
                      fixture=fixture)
    except InvalidInput:
        # Error text is already a fixed local message in our own validation;
        # upstream and SQLite exceptions are not printed.
        parser.exit(2, "Agent Lab feed: invalid configuration, plan, prompt or journal\n")
    except (OSError, ValueError, sqlite3.Error, KeyError, TypeError, RecursionError):
        parser.exit(2, "Agent Lab feed: could not read configuration or journal\n")
    print(json_bytes(result).decode("ascii"))
    code = {"slot_expired": 3, "model_failed": 3, "model_reserved": 3, "feed_unavailable": 4}.get(result["outcome"], 0)
    if code:
        parser.exit(code)


if __name__ == "__main__":
    main()
