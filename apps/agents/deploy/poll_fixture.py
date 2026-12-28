"""Private staging of the real paper polling loop with injected HTTP fixtures."""

import argparse
import json
import signal
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from threading import Event, Thread
from urllib.parse import urlsplit

from ..alpaca import AlpacaMarketData, AlpacaPaper
from ..model_gateway import HttpResponse, ModelConfig, ModelGateway
from ..paper_poll import EXIT_CONFIG, EXIT_SOFTWARE, EXIT_UNHEALTHY, make_poll_runtime, run_polls
from ..runtime import GuardError, SessionConfig
from .supervisor import LEASE_TTL, beat, health_report, runtime_dsn, state_dir

SYMBOL = "AAPL"
ACCOUNT = "staging-poll-fixture"
SESSION = "staging-poll-fixture"
MODEL = "gpt-4o-mini-2024-07-18"
POLL_SECONDS = 2


def fixtures():
    def payload(value):
        return 200, json.dumps(value).encode()

    def broker(method, url, _headers, _body):
        parsed = urlsplit(url)
        assert method == "GET" and parsed.netloc == "paper-api.alpaca.markets", "fixture permits reads only"
        if parsed.path == "/v2/clock":
            now = datetime.now(timezone.utc)
            return payload({"is_open": True, "timestamp": now.isoformat(),
                            "next_close": (now + timedelta(hours=1)).isoformat()})
        if parsed.path == "/v2/account":
            return payload({"id": ACCOUNT, "currency": "USD", "status": "ACTIVE", "cash": "1000",
                            "account_blocked": False, "trading_blocked": False})
        if parsed.path == f"/v2/assets/{SYMBOL}":
            return payload({"symbol": SYMBOL, "class": "us_equity", "status": "active", "tradable": True})
        if parsed.path == f"/v2/positions/{SYMBOL}":
            return 404, b""
        raise AssertionError("unexpected paper request")

    def market(method, url, _headers, _body):
        parsed = urlsplit(url)
        assert method == "GET" and parsed.netloc == "data.alpaca.markets", "fixture permits reads only"
        now = datetime.now(timezone.utc)
        if parsed.path == "/v2/stocks/bars":
            start = now.replace(second=0, microsecond=0) - timedelta(minutes=2)
            return payload({"bars": {SYMBOL: [{"t": start.isoformat(), "o": 100, "h": 101,
                                              "l": 99, "c": 100, "v": 20}]}, "next_page_token": None})
        if parsed.path == "/v2/stocks/quotes/latest":
            return payload({"quotes": {SYMBOL: {"t": now.isoformat(), "ap": 100, "bp": 99.99}}})
        raise AssertionError("unexpected market request")

    def provider(host, path, *_args):
        assert (host, path) == ("api.openai.com", "/v1/chat/completions"), "unexpected fixture provider"
        _, body = payload({"model": MODEL, "usage": {"prompt_tokens": 130, "completion_tokens": 15},
                           "choices": [{"finish_reason": "stop",
                                       "message": {"content": '{"action":"hold","weight":null}'}}]})
        return HttpResponse(200, body)

    return (
        AlpacaPaper("fixture-paper-key", "fixture-paper-secret", transport=broker, expected_account_id=ACCOUNT),
        AlpacaMarketData(transport=market),
        ModelGateway(ModelConfig("openai", MODEL, 2048, 64, 1, 1, 1_000_000, 2_112_000_000,
                                 timeout_seconds=1), "fixture-model-key", transport=provider),
    )


class ModelHealthSampler:
    """One read-only sampler; only the polling thread writes heartbeats."""

    def __init__(self, read):
        self._read = read
        self._pending = Event()
        self._stopped = Event()
        self._sample = None
        try:
            self._worker = Thread(target=self._sample_loop, daemon=True)
            self._worker.start()
        except (OSError, RuntimeError):
            self._stopped.set()

    def _sample_loop(self):
        while True:
            self._pending.wait()
            self._pending.clear()
            if self._stopped.is_set():
                break
            started = time.time()
            try:
                reason = self._read()
            except Exception:
                # Best-effort diagnostics never influence worker admission or
                # leak database diagnostics. Invalidate any previous sample.
                self._sample = None
            else:
                if not self._stopped.is_set():
                    self._sample = (started, reason)

    def report(self):
        sample = self._sample
        if sample is None or self._stopped.is_set():
            return {}
        started, reason = sample
        if not 0 <= time.time() - started < LEASE_TTL:
            return {}
        return {"model_health_available": True, "model_stop_reason": reason, "model_sample_epoch": started}

    def request(self):
        if not self._stopped.is_set():
            # A stalled connection never creates another worker or a queued
            # request per tick; at most one extra refresh is coalesced.
            self._pending.set()

    def close(self):
        self._stopped.set()
        self._pending.set()
        # Do not join the daemon; an in-flight bounded read has no write path
        # and cannot delay exit or renew the heartbeat after shutdown.


def publish_tick(marker, line, sampler):
    event = json.loads(line)
    is_success = event["event"] == "tick_result"
    if is_success:
        event.update(sampler.report())
    update_heartbeat(marker, event)
    if is_success:
        sampler.request()
    print(line, flush=True)


def update_heartbeat(marker, event):
    """Report worker liveness and only the fixed model availability fields."""
    if event["event"] == "tick_result":
        reason = event["reason"]
        beat(marker, paused=reason in {"paused", "balance_reconciled", "repeated_failures", "venue_mismatch"},
             braked=reason == "repeated_failures",
             model_health_available=event.get("model_health_available") is True,
             model_stop_reason=event.get("model_stop_reason"),
             model_sample_epoch=event.get("model_sample_epoch"))
    else:
        marker.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["supervise", "health"])
    args = parser.parse_args()
    directory = state_dir()
    marker = directory / "poll-heartbeat.json"
    if args.command == "health":
        report = health_report(marker)
        print(json.dumps(report, sort_keys=True))
        raise SystemExit(0 if report["runtime_healthy"] else 1)

    try:
        from psycopg import OperationalError
    except ImportError:
        parser.exit(EXIT_CONFIG, "Paper staging requires the PostgreSQL driver.\n")

    stopped = Event()
    signal.signal(signal.SIGTERM, lambda *_: stopped.set())
    signal.signal(signal.SIGINT, lambda *_: stopped.set())

    def wait(seconds):
        if stopped.wait(seconds):
            raise SystemExit(0)

    sampler = None
    try:
        directory.mkdir(parents=True, exist_ok=True)
        marker.unlink(missing_ok=True)
        try:
            dsn = runtime_dsn()
        except (OSError, RuntimeError):
            raise GuardError("invalid staging database configuration") from None
        runtime = make_poll_runtime(dsn)
        runtime.initialize()
        runtime.create_session(SESSION, SessionConfig(SYMBOL, Decimal(1000), Decimal(300),
                                                     paper_account_id=ACCOUNT))
        sampler = ModelHealthSampler(lambda: runtime.model_stop_reason(SESSION))
        result = run_polls(runtime, SESSION, *fixtures(), max_weight=Decimal("0.5"), ticks=20_160,
                           interval_seconds=POLL_SECONDS, sleeper=wait,
                           emit=lambda line: publish_tick(marker, line, sampler))
        raise SystemExit(result)
    except OperationalError:
        parser.exit(EXIT_UNHEALTHY, "Unable to initialize the paper staging session in PostgreSQL.\n")
    except GuardError:
        parser.exit(EXIT_CONFIG, "Paper staging setup rejected; check private configuration.\n")
    except Exception:
        parser.exit(EXIT_SOFTWARE, "Unexpected paper staging software error.\n")
    finally:
        if sampler is not None:
            sampler.close()
        try:
            marker.unlink(missing_ok=True)
        except OSError:
            parser.exit(EXIT_SOFTWARE, "Unable to clear the paper staging heartbeat.\n")


if __name__ == "__main__":
    main()
