"""One real PostgreSQL policy-to-fill path with injected, networkless transports."""

import json
import os
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest import TestCase, skipUnless
from urllib.parse import urlsplit
from uuid import uuid4

from apps.agents.alpaca import AlpacaMarketData, AlpacaPaper
from apps.agents.cycle import DecisionInput, PaperBalances, RiskLimits, run_cycle
from apps.agents.model_gateway import HttpResponse, ModelConfig, ModelGateway
from apps.agents.paper import Bar
from apps.agents.paper_poll import poll_once
from apps.agents.runtime import PaperRuntime, SessionConfig

D = Decimal
DSN = os.getenv("QBT_AGENTS_TEST_DSN")


@skipUnless(DSN, "requires disposable QBT_AGENTS_TEST_DSN")
class PaperStackTests(TestCase):
    def test_cost_reservation_is_pinned_and_survives_takeover(self):
        rt = PaperRuntime(DSN)
        rt.initialize()
        sid = uuid4().hex
        rt.create_session(sid, SessionConfig("AAPL", D(1000), D(300)))
        one = rt.claim(sid, "worker-one")
        max_policy = ("a" * 64, 10, 3, 25)
        self.assertTrue(rt.reserve_model_call(one, "bar-1", *max_policy))
        rt.release(one)
        two = rt.claim(sid, "worker-two")
        self.assertFalse(rt.reserve_model_call(two, "bar-1", *max_policy))
        self.assertFalse(rt.reserve_model_call(two, "bar-2", "b" * 64, 10, 3, 25))
        self.assertTrue(rt.reserve_model_call(two, "bar-2", *max_policy))
        self.assertFalse(rt.reserve_model_call(two, "bar-3", *max_policy))
        self.assertEqual(len([v for v in rt.journal(sid) if v["kind"] == "model_reserved"]), 2)

    def test_preflight_expiry_cancels_but_attempted_post_stays_uncertain(self):
        rt = PaperRuntime(DSN)
        rt.initialize()
        for case in ("quote_deadline", "observation_deadline", "post_timeout"):
            with self.subTest(case=case):
                self.assert_dispatch_deadline(rt, case)

    def assert_dispatch_deadline(self, rt, case):
        sid, account = uuid4().hex, uuid4().hex
        rt.create_session(sid, SessionConfig("AAPL", D(1000), D(300), max_observation_age_seconds=20,
                                             paper_account_id=account))
        now = datetime.now(timezone.utc)
        adapter_time = now
        observed_at = now - timedelta(seconds=10)
        quote_time = now - timedelta(seconds=1)
        quote_age = 8 if case == "quote_deadline" else 30
        deadline = min(observed_at + timedelta(seconds=20), quote_time + timedelta(seconds=quote_age))
        market = DecisionInput("AAPL", Bar(observed_at, D(100), D(100)), 1, D(100), D(99), quote_time, True)
        calls = []

        class Buy:
            def propose(self, _snapshot):
                return {"action": "target_weight", "weight": "0.2"}

        def broker(method, url, _headers, _body):
            nonlocal adapter_time
            path = urlsplit(url).path
            calls.append((method, path))
            if (method, path) == ("GET", "/v2/account"):
                return 200, json.dumps({"id": account, "currency": "USD", "status": "ACTIVE",
                                        "account_blocked": False, "trading_blocked": False,
                                        "cash": "1000"}).encode()
            if (method, path) == ("GET", "/v2/assets/AAPL"):
                return 200, b'{"symbol":"AAPL","class":"us_equity","status":"active","tradable":true}'
            if (method, path) == ("GET", "/v2/clock"):
                if case != "post_timeout":
                    adapter_time = deadline + timedelta(microseconds=1)
                return 200, json.dumps({"timestamp": adapter_time.isoformat(), "is_open": True,
                                        "next_close": (now + timedelta(hours=1)).isoformat()}).encode()
            self.assertEqual((method, path), ("POST", "/v2/orders"))
            adapter_time = deadline + timedelta(microseconds=1)
            raise TimeoutError("ambiguous response")

        venue = AlpacaPaper("paper-key", "paper-secret", transport=broker,
                            now=lambda: adapter_time, expected_account_id=account)
        lease = rt.claim(sid, "worker")
        result = run_cycle(rt, lease, venue, Buy(), market, PaperBalances(account, D(1000), D(0)),
                           RiskLimits(D("0.5"), D(1), D("0.01"), quote_age), now=now)
        snapshot = rt.status(sid)
        row, = snapshot["orders"]
        events = rt.journal(sid)
        self.assertEqual(next(e["payload"]["submission_deadline"] for e in events if e["kind"] == "queued"),
                         deadline.isoformat())
        self.assertEqual((snapshot["cash"], snapshot["position"]), (D(1000), D(0)))
        with rt._transaction() as db:
            reserved = rt._reservations(db, sid)
        if case == "post_timeout":
            self.assertEqual(calls.count(("POST", "/v2/orders")), 1)
            self.assertEqual((result.reason, row["state"], snapshot["pause_reason"], reserved),
                             ("reconciliation_required", "uncertain", "dispatch_uncertain", (D(200), D(0))))
            self.assertNotIn("unsent_canceled", [e["kind"] for e in events])
        else:
            self.assertNotIn(("POST", "/v2/orders"), calls)
            self.assertEqual((result.reason, row["state"], row["cancel_reason"], reserved),
                             ("submission_deadline_expired", "canceled", "submission_deadline_expired",
                              (D(0), D(0))))
            self.assertIn("dispatch_marked", [e["kind"] for e in events])
            self.assertEqual(events[-1]["kind"], "unsent_canceled")
            self.assertEqual(events[-1]["payload"]["reason"], "submission_deadline_expired")

    def test_gateway_to_venue_and_restart_does_not_duplicate_order(self):
        rt = PaperRuntime(DSN)
        rt.initialize()
        sid, account = uuid4().hex, uuid4().hex
        rt.create_session(sid, SessionConfig("AAPL", D(1000), D(300), paper_account_id=account))
        now = datetime.now(timezone.utc)
        provider_calls = []
        order_calls = []
        model = "gpt-4o-mini-2024-07-18"

        def provider(*args):
            provider_calls.append(args[0])
            return HttpResponse(200, json.dumps({
                "model": model,
                "usage": {"prompt_tokens": 130, "completion_tokens": 15},
                "choices": [{"finish_reason": "stop",
                             "message": {"content": '{"action":"target_weight","weight":"0.25"}'}}],
            }).encode())

        model_gateway = ModelGateway(ModelConfig(
            provider="openai", model=model, input_token_cap=2048, output_token_cap=64,
            input_nano_usd_per_token=150, output_nano_usd_per_token=600, max_calls=10,
            max_reserved_nano_usd=10_000_000, timeout_seconds=1,
        ), "fixture-model-key", transport=provider)

        def broker(method, url, headers, body):
            self.assertEqual(urlsplit(url).netloc, "paper-api.alpaca.markets")
            path = urlsplit(url).path
            if (method, path) == ("GET", "/v2/account"):
                return 200, json.dumps({"id": account, "currency": "USD", "status": "ACTIVE",
                                       "account_blocked": False, "trading_blocked": False,
                                       "cash": "800" if order_calls else "1000"}).encode()
            if (method, path) == ("GET", "/v2/assets/AAPL"):
                return 200, b'{"symbol":"AAPL","class":"us_equity","status":"active","tradable":true}'
            if (method, path) == ("GET", "/v2/clock"):
                return 200, json.dumps({"timestamp": now.isoformat(), "is_open": True,
                                       "next_close": (now + timedelta(hours=1)).isoformat()}).encode()
            if (method, path) == ("GET", "/v2/positions/AAPL"):
                if not order_calls:
                    return 404, b""
                return 200, b'{"symbol":"AAPL","side":"long","qty":"2","qty_available":"2"}'
            self.assertEqual((method, path), ("POST", "/v2/orders"))
            args = json.loads(body)
            self.assertEqual(args["qty"], "2")
            order_calls.append(args["client_order_id"])
            return 201, json.dumps({**args, "id": "paper-order", "status": "filled",
                                    "filled_qty": "2", "filled_avg_price": "100"}).encode()

        venue = AlpacaPaper("fixture-paper-key", "fixture-paper-secret",
                            transport=broker, now=lambda: now, expected_account_id=account)
        def market(method, url, headers, body):
            u = urlsplit(url)
            self.assertEqual((method, u.netloc, body), ("GET", "data.alpaca.markets", None))
            self.assertNotIn("APCA-API-KEY-ID", headers)
            if u.path == "/v2/stocks/bars":
                row = {"t": (now - timedelta(seconds=62)).isoformat(),
                       "o": 100, "h": 101, "l": 99, "c": 100, "v": 20}
                return 200, json.dumps({"bars": {"AAPL": [row]}, "next_page_token": None}).encode()
            self.assertEqual(u.path, "/v2/stocks/quotes/latest")
            return 200, json.dumps({"quotes": {"AAPL": {"t": (now - timedelta(seconds=1)).isoformat(),
                                                       "ap": 100, "bp": 99.99}}}).encode()

        source = AlpacaMarketData(transport=market)
        worker = rt.claim(sid, "worker-one")
        result = poll_once(rt, worker, venue, source, model_gateway, max_weight=D("0.5"), now=now)
        self.assertIsNotNone(result.client_order_id)
        self.assertEqual(order_calls, [result.client_order_id])
        self.assertEqual((rt.status(sid)["cash"], rt.status(sid)["position"]), (D(800), D(2)))
        rt.release(worker)
        restarted = rt.claim(sid, "worker-two")
        repeat = poll_once(rt, restarted, venue, source, model_gateway, max_weight=D("0.5"), now=now)
        self.assertEqual(repeat.reason, "already_decided")
        self.assertEqual(len(order_calls), 1)
        self.assertEqual(len(provider_calls), 1)
        journal = rt.journal(sid)
        self.assertNotIn("fixture-model-key", repr(journal))
        self.assertNotIn("fixture-paper-secret", repr(journal))
        self.assertTrue(any("provider_request_sha256" in str(row) for row in journal))
