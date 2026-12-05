import json
import threading
import time
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import patch

from apps.agents.model_gateway import Failure, HttpResponse, ModelConfig, ModelGateway
from apps.agents.paper import Bar, Settings, Snapshot, run_paper

OPENAI = "gpt-4o-mini-2024-07-18"
ANTHROPIC = "claude-sonnet-4-5-20250929"
SENTINEL = "KEY-shall-not-leak"
OBS = Snapshot(
    "BTC", 0, Bar(datetime(2026, 12, 4, tzinfo=timezone.utc), Decimal("20"), Decimal("21")),
    Decimal("100"), Decimal("0"), Decimal("100"),
)


def config(provider="openai", **updates):
    return replace(ModelConfig(
        provider=provider,
        model=OPENAI if provider == "openai" else ANTHROPIC,
        input_token_cap=2048,
        output_token_cap=64,
        input_nano_usd_per_token=150,
        output_nano_usd_per_token=600,
        max_calls=10,
        max_reserved_nano_usd=10_000_000,
        timeout_seconds=1,
    ), **updates)


def response(variant="openai", intent=None, **extra):
    if intent is None:
        intent = {"action": "target_weight", "weight": "0.25"}
    if variant == "openai":
        data = {
            "model": OPENAI,
            "usage": {"prompt_tokens": 130, "completion_tokens": 15},
            "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(intent)}}],
        }
    else:
        data = {
            "model": ANTHROPIC,
            "usage": {"input_tokens": 130, "output_tokens": 15, "cache_read_input_tokens": 5},
            "stop_reason": "tool_use",
            "content": [{"type": "tool_use", "name": "qbt_intent", "input": intent}],
        }
    data.update(extra)
    return HttpResponse(200, json.dumps(data).encode())


class GatewayTests(unittest.TestCase):
    def test_both_protocols_use_minimal_closed_bar_and_typed_receipt(self):
        for provider, host, path in (
            ("openai", "api.openai.com", "/v1/chat/completions"),
            ("anthropic", "api.anthropic.com", "/v1/messages"),
        ):
            with self.subTest(provider=provider):
                calls = []

                def stub(*args, calls=calls, provider=provider):
                    calls.append(args)
                    return response(provider)

                g = ModelGateway(config(provider), SENTINEL, transport=stub)
                got = g.decide(OBS)
                self.assertEqual(got.proposal.as_record(), {"action": "target_weight", "weight": "0.25"})
                self.assertEqual(got.receipt.provider, provider)
                self.assertIsNone(got.receipt.failure)
                self.assertEqual(got.receipt.input_tokens, 130 if provider == "openai" else 135)
                self.assertEqual(got.receipt.output_tokens, 15)
                self.assertRegex(got.receipt.request_sha256, r"^[a-f0-9]{64}$")
                self.assertNotIn(SENTINEL, json.dumps(got.as_record()))
                self.assertEqual(len(calls), 1)
                h, p, hdr, raw, timeout, limit = calls[0]
                self.assertEqual((h, p), (host, path))
                self.assertEqual((timeout, limit), (1, 32768))
                self.assertNotIn(SENTINEL.encode(), raw)
                packet = json.loads(raw)
                obs = json.loads(packet["messages"][-1]["content"])
                self.assertEqual(set(obs), {
                    "protocol_version", "bar_index", "symbol", "timestamp", "open", "close",
                    "cash", "quantity", "equity",
                })
                if provider == "openai":
                    self.assertEqual(hdr["Authorization"], "Bearer " + SENTINEL)
                    self.assertTrue(packet["response_format"]["json_schema"]["strict"])
                    self.assertEqual(packet["max_completion_tokens"], 64)
                else:
                    self.assertEqual(hdr["x-api-key"], SENTINEL)
                    self.assertTrue(packet["tools"][0]["strict"])
                    self.assertTrue(packet["tool_choice"]["disable_parallel_tool_use"])
                    self.assertEqual(packet["max_tokens"], 64)

    def test_hold_and_invalid_output_never_yield_a_target(self):
        for intent, reason in [
            ({"action": "hold", "weight": None}, None),
            ({"action": "hold", "weight": "0.01"}, Failure.INVALID_RESPONSE),
            ({"action": "target_weight", "weight": 0.3}, Failure.INVALID_RESPONSE),
            ({"action": "target_weight", "weight": "1.01"}, Failure.INVALID_RESPONSE),
            ({"action": "sell", "weight": "0"}, Failure.INVALID_RESPONSE),
            ({"action": "target_weight", "weight": "0", "token": SENTINEL}, Failure.INVALID_RESPONSE),
        ]:
            with self.subTest(intent=intent):
                g = ModelGateway(config(), SENTINEL, transport=lambda *_, intent=intent: response(intent=intent))
                got = g.decide(OBS)
                self.assertEqual(got.proposal.as_record(), {"action": "hold"})
                self.assertEqual(got.receipt.failure, reason)

    def test_provider_errors_are_redacted_and_fail_closed(self):
        def boom(*_):
            raise OSError(SENTINEL)

        bad = [
            (boom, Failure.PROVIDER_ERROR),
            (lambda *_: HttpResponse(302, b""), Failure.PROVIDER_ERROR),
            (lambda *_: HttpResponse(429, SENTINEL.encode()), Failure.RATE_LIMITED),
            (lambda *_: HttpResponse(200, b"a" * 32769), Failure.RESPONSE_TOO_LARGE),
            (lambda *_: HttpResponse(200, b'{"b":1,"b":2}'), Failure.INVALID_RESPONSE),
            (lambda *_: response(model=OPENAI + "-changed"), Failure.MODEL_MISMATCH),
            (lambda *_: response(choices=[{
                "finish_reason": "stop", "message": {"refusal": SENTINEL},
            }]), Failure.REFUSED),
            (lambda *_: response(choices=[{
                "finish_reason": "length", "message": {"content": '{ "action":"hold" }'},
            }]), Failure.INVALID_RESPONSE),
        ]
        for stub, reason in bad:
            with self.subTest(reason=reason):
                g = ModelGateway(config(), SENTINEL, transport=stub)
                got = g.decide(OBS)
                self.assertEqual(got.proposal.as_record(), {"action": "hold"})
                self.assertEqual(got.receipt.failure, reason)
                self.assertNotIn(SENTINEL, json.dumps(got.as_record()))
                self.assertEqual(got.receipt.reserved_nano_usd, config().reservation)

    def test_cost_count_cap_and_invalid_observations_make_no_extra_calls(self):
        for updates in ({"max_calls": 1}, {"max_reserved_nano_usd": config().reservation}):
            calls = []
            def stub(*a, calls=calls):
                calls.append(a)
                return response()

            g = ModelGateway(config(**updates), SENTINEL, transport=stub)
            invalid = g.decide(replace(OBS, symbol="non-public note"))
            self.assertEqual(invalid.receipt.failure, Failure.INVALID_OBSERVATION)
            self.assertIsNone(g.decide(OBS).receipt.failure)
            self.assertEqual(g.decide(OBS).receipt.failure, Failure.BUDGET_EXHAUSTED)
            self.assertEqual(len(calls), 1)
        g = ModelGateway(config(max_request_bytes=32), SENTINEL, transport=self.fail)
        self.assertEqual(g.decide(OBS).receipt.failure, Failure.REQUEST_TOO_LARGE)
        g = ModelGateway(config(), SENTINEL, transport=lambda *_: response(
            usage={"prompt_tokens": 2049, "completion_tokens": 10},
        ))
        self.assertEqual(g.decide(OBS).receipt.failure, Failure.USAGE_EXCEEDED)
        self.assertEqual(g.decide(OBS).receipt.failure, Failure.BUDGET_EXHAUSTED)

    def test_timeout_returns_hold_without_releasing_an_inflight_slot(self):
        unblock = threading.Event()
        entered = threading.Event()

        def hang(*_):
            entered.set()
            unblock.wait(1)
            return response()

        gateway = ModelGateway(config(timeout_seconds=0.025), SENTINEL, transport=hang)
        start = time.monotonic()
        try:
            self.assertEqual(gateway.decide(OBS).receipt.failure, Failure.TIMEOUT)
            self.assertTrue(entered.is_set())
            self.assertLess(time.monotonic() - start, 0.5)
            self.assertEqual(gateway.decide(OBS).receipt.failure, Failure.BUSY)
        finally:
            unblock.set()

    @patch("apps.agents.model_gateway.http.client.HTTPSConnection")
    def test_default_transport_does_not_follow_redirect_or_read_error_body(self, connection):
        conn = connection.return_value
        conn.getresponse.return_value.status = 302
        gateway = ModelGateway(config(), SENTINEL)
        self.assertEqual(gateway.decide(OBS).receipt.failure, Failure.PROVIDER_ERROR)
        connection.assert_called_once_with("api.openai.com", timeout=1)
        self.assertEqual(conn.request.call_args.args, ("POST", "/v1/chat/completions"))
        conn.getresponse.return_value.read.assert_not_called()
        conn.close.assert_called_once()

    def test_paper_entrypoint_accepts_gateway_without_exposing_receipt_or_secret(self):
        bars = [OBS.closed_bar, replace(OBS.closed_bar, timestamp=datetime(2026, 12, 4, 1, tzinfo=timezone.utc))]
        g = ModelGateway(config(), SENTINEL, transport=lambda *_: response())
        journal = run_paper(bars, "dataset", Settings.from_values("BTC", "100", "0.5"), g)
        events = [json.loads(line) for line in journal.splitlines()]
        fills = [f for f in events if f["event"] == "paper_fill"]
        self.assertEqual([(x["bar"], x["quantity"]) for x in fills], [(1, "1.25")])
        self.assertNotIn(SENTINEL, json.dumps(events))

    def test_config_rejects_moving_aliases_and_invalid_dates(self):
        for model in ("gpt-4o-mini", "gpt-4o-mini-2024-02-31", "https://example.com/2024-07-18"):
            with self.assertRaises(ValueError):
                config(model=model)
        with self.assertRaises(ValueError):
            config("anthropic", model="claude-sonnet-4-5-latest")


if __name__ == "__main__":
    unittest.main()
