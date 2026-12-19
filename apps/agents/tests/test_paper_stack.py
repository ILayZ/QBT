"""One real PostgreSQL policy-to-fill path with injected, networkless transports."""

import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from threading import Barrier, Event
from unittest import TestCase, skipUnless
from urllib.parse import urlsplit
from uuid import uuid4

from apps.agents.alpaca import AlpacaMarketData, AlpacaPaper
from apps.agents.cycle import DecisionInput, PaperBalances, RiskLimits, run_cycle
from apps.agents.model_gateway import Failure, HttpResponse, ModelConfig, ModelGateway, Receipt
from apps.agents.paper import Bar, Snapshot
from apps.agents.paper_poll import poll_once
from apps.agents.runtime import GuardError, LeaseLost, Observation, PaperRuntime, SessionConfig

D = Decimal
DSN = os.getenv("QBT_AGENTS_TEST_DSN")


@skipUnless(DSN, "requires disposable QBT_AGENTS_TEST_DSN")
class PaperStackTests(TestCase):
    def test_wrong_pinned_account_quarantines_dispatch_and_survives_restart(self):
        rt = PaperRuntime(DSN)
        rt.initialize()
        sid, expected = uuid4().hex, uuid4().hex
        rt.create_session(sid, SessionConfig("BTC/USD", D(1000), D(300), paper_account_id=expected))
        lease = rt.claim(sid, "worker-one")
        cid = rt.queue(lease, Observation("bar-1", datetime.now(timezone.utc), {}), "buy", D(1), D(100))
        calls = []

        def broker(method, url, headers, body):
            calls.append((method, urlsplit(url).path))
            return 200, json.dumps({"id": "not-the-pinned-account"}).encode()

        venue = AlpacaPaper("fixture-key", "fixture-secret", transport=broker, expected_account_id=expected)
        self.assertIsNone(rt.dispatch_one(lease, venue))
        self.assertEqual(calls, [("GET", "/v2/account")])
        self.assertEqual(rt.order(sid, cid)["state"], "canceled")
        self.assertEqual(rt.status(sid)["pause_reason"], "venue_mismatch")
        events = rt.journal(sid)
        self.assertEqual(events[-2]["kind"], "venue_account_mismatch")
        self.assertEqual(events[-1]["kind"], "unsent_canceled")
        self.assertEqual(events[-1]["payload"]["reason"], "venue_account_mismatch")
        self.assertNotIn("not-the-pinned-account", json.dumps([x["payload"] for x in events]))
        rt.release(lease)
        restarted = rt.claim(sid, "worker-two")
        with self.assertRaisesRegex(GuardError, "reconcile uncertainty before unpausing"):
            rt.operator_set_paused(sid, False, operator="ops")
        self.assertIsNone(rt.dispatch_one(restarted, venue))
        self.assertEqual(calls, [("GET", "/v2/account")])

    def test_wrong_pinned_account_in_poll_quarantines_without_decision(self):
        rt = PaperRuntime(DSN)
        rt.initialize()
        sid, expected = uuid4().hex, uuid4().hex
        rt.create_session(sid, SessionConfig("BTC/USD", D(1000), D(300), paper_account_id=expected))
        lease = rt.claim(sid, "worker-one")
        calls = []

        def broker(method, url, headers, body):
            calls.append((method, urlsplit(url).path))
            return 200, json.dumps({"id": "different-paper-account"}).encode()

        venue = AlpacaPaper("fixture-key", "fixture-secret", transport=broker, expected_account_id=expected)
        result = poll_once(rt, lease, venue, None, None, max_weight=D("0.5"))
        self.assertEqual((result.state, result.reason, result.error_class), ("waiting", "venue_mismatch", None))
        self.assertEqual(rt.status(sid)["pause_reason"], "venue_mismatch")
        self.assertEqual(calls, [("GET", "/v2/account")])

    def test_cost_reservation_is_pinned_and_survives_takeover(self):
        rt = PaperRuntime(DSN)
        rt.initialize()
        sid = uuid4().hex
        rt.create_session(sid, SessionConfig("AAPL", D(1000), D(300)))
        one = rt.claim(sid, "worker-one")
        max_policy = ("a" * 64, 10, 3, 25)
        self.assertTrue(rt.reserve_model_call(one, "bar-1", *max_policy))
        preflight = Receipt(1, "openai", "fixture", "a" * 64, None, None, 0, None, None,
                            Failure.REQUEST_TOO_LARGE)
        self.assertEqual(rt.record_model_receipt(one, "bar-1", preflight), "not_sent")
        rt.release(one)
        two = rt.claim(sid, "worker-two")
        self.assertFalse(rt.reserve_model_call(two, "bar-1", *max_policy))
        self.assertFalse(rt.reserve_model_call(two, "bar-2", "b" * 64, 10, 3, 25))
        self.assertTrue(rt.reserve_model_call(two, "bar-2", *max_policy))
        self.assertFalse(rt.reserve_model_call(two, "bar-3", *max_policy))
        self.assertEqual(len([v for v in rt.journal(sid) if v["kind"] == "model_reserved"]), 2)

    def test_model_receipts_are_idempotent_and_never_refund_reservations(self):
        rt = PaperRuntime(DSN)
        rt.initialize()
        sid = uuid4().hex
        rt.create_session(sid, SessionConfig("AAPL", D(1000), D(300)))
        one = rt.claim(sid, "worker-one")
        owner = "a" * 64
        policy = (owner, 10, 5, 40)
        receipt = Receipt(1, "openai", "fixture", owner, "c" * 64, 1, 10, 1, 1, None, 2)
        start = Barrier(2, timeout=5)

        def reserve_and_return():
            start.wait()
            return PaperRuntime(DSN).reserve_model_call(one, "bar-1", *policy)

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual(list(pool.map(lambda _: reserve_and_return(), range(2))), [True, False])
        start = Barrier(2, timeout=5)

        def settle():
            start.wait()
            return PaperRuntime(DSN).record_model_receipt(one, "bar-1", receipt)

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(list(pool.map(lambda _: settle(), range(2))), ["reported", "reported"])
        # Independently pin the database invariant used by the evidence join,
        # not just the runtime's application-level idempotency check.
        from psycopg import connect
        from psycopg.errors import UniqueViolation

        with self.assertRaises(UniqueViolation) as duplicate, connect(DSN) as db:
            db.execute(
                "INSERT INTO agents_journal (session_id, kind, payload) "
                "SELECT session_id, kind, payload FROM agents_journal "
                "WHERE session_id=%s AND kind='model_receipt' AND payload->>'observation_id'=%s",
                (sid, "bar-1"),
            )
        self.assertEqual(duplicate.exception.diag.constraint_name, "agents_journal_model_receipt")
        with self.assertRaisesRegex(GuardError, "different receipt"):
            rt.record_model_receipt(one, "bar-1", replace(receipt, estimated_nano_usd=3))
        self.assertTrue(rt.reserve_model_call(one, "bar-2", *policy))
        self.assertEqual(rt.record_model_receipt(one, "bar-2", replace(
            receipt, input_tokens=None, output_tokens=None, estimated_nano_usd=None, failure=Failure.PROVIDER_ERROR,
        )), "usage_unknown")
        self.assertTrue(rt.reserve_model_call(one, "bar-3", *policy))
        self.assertEqual(rt.record_model_receipt(one, "bar-3", replace(receipt, config_sha256="b" * 64)), "unmatched")
        self.assertTrue(rt.reserve_model_call(one, "bar-4", *policy))
        self.assertFalse(rt.reserve_model_call(one, "bar-5", *policy))  # No refund within the same epoch.
        before = rt.journal(sid)
        first = rt.model_recovery_evidence(sid, limit=1)
        self.assertEqual(first["lease_epoch"], one.epoch)
        self.assertEqual(first["journal_through_seq"], before[-1]["seq"])
        reserved, settled = (
            row for row in before if row["payload"].get("observation_id") == "bar-2"
        )
        self.assertEqual(first["entries"], [{
            "seq": first["next_after"], "observation_id": "bar-2", "config_sha256": owner,
            "reserved_nano_usd": 10, "reservation_epoch": one.epoch, "receipt_status": "usage_unknown",
            "request_sha256": "c" * 64, "failure": Failure.PROVIDER_ERROR.value, "epoch_relation": "same",
            "reservation_recorded_at": reserved["recorded_at"].astimezone(timezone.utc).isoformat(),
            "receipt_seq": settled["seq"], "receipt_recorded_at": settled["recorded_at"].astimezone(
                timezone.utc,
            ).isoformat(),
            "estimated_nano_usd": None, "input_tokens": None, "output_tokens": None,
        }])
        last = rt.model_recovery_evidence(sid, after=first["next_after"])
        self.assertIsNone(last["next_after"])
        self.assertEqual([(r["observation_id"], r["receipt_status"], r["request_sha256"]) for r in last["entries"]],
                         [("bar-3", "unmatched", None), ("bar-4", None, None)])
        with self.assertRaisesRegex(GuardError, "sequence cursor"):
            rt.model_recovery_evidence(sid, after=1 << 63)
        self.assertEqual(rt.journal(sid), before)
        rt.release(one)

        # A separate runtime and lease cannot settle a predecessor's orphan.
        restarted = PaperRuntime(DSN)
        two = restarted.claim(sid, "worker-two")
        with self.assertRaises(LeaseLost):
            restarted.record_model_receipt(one, "bar-4", receipt)
        with self.assertRaisesRegex(GuardError, "lease epoch"):
            restarted.record_model_receipt(two, "bar-4", receipt)
        self.assertFalse(restarted.reserve_model_call(two, "bar-4", *policy))
        self.assertFalse(restarted.reserve_model_call(two, "bar-5", *policy))
        before = rt.journal(sid)
        evidence = subprocess.check_output(
            [sys.executable, "-m", "apps.agents.operator", "--session", sid, "--confirm-paper-only",
             "model-recovery-evidence", "--limit", "1", "--after", str(first["next_after"])],
            env={**os.environ, "QBT_AGENTS_DSN": DSN}, text=True,
        )
        page = json.loads(evidence)
        self.assertEqual(page["lease_epoch"], two.epoch)
        self.assertEqual(page["entries"][0]["epoch_relation"], "different")
        self.assertEqual(page["entries"][0]["observation_id"], "bar-3")
        self.assertEqual(rt.journal(sid), before)
        report = subprocess.check_output(
            [sys.executable, "-m", "apps.agents.operator", "--session", sid, "--confirm-paper-only", "model-budget"],
            env={**os.environ, "QBT_AGENTS_DSN": DSN}, text=True,
        )
        self.assertEqual(json.loads(report), {
            "reservations": 4, "receipts": 3, "priced_receipts": 1, "usage_unknown": 1,
            "unmatched_receipts": 1, "overages": 0, "reservations_without_receipt": 1,
            "reserved_nano_usd": 40, "estimated_nano_usd": 2, "not_sent": 0, "timeouts": 0,
            "unresolved_prior_epoch": 3, "model_stop_reason": "unresolved_prior_epoch",
        })

    def test_legacy_timeout_and_overage_recovery_evidence_binds_to_journal_prefix(self):
        from psycopg import connect

        rt = PaperRuntime(DSN)
        rt.initialize()
        sid = uuid4().hex
        rt.create_session(sid, SessionConfig("AAPL", D(1000), D(300)))
        one = rt.claim(sid, "worker-one")
        owner = "a" * 64
        policy = (owner, 10, 5, 50)
        self.assertTrue(rt.reserve_model_call(one, "bar-1", *policy))
        self.assertTrue(rt.reserve_model_call(one, "bar-2", *policy))
        # A recorded timeout with known usage is included by the timeout
        # predicate even though its status is not otherwise anomalous.
        timeout = Receipt(1, "openai", "fixture", owner, "c" * 64, 1, 10, 5, 2, Failure.TIMEOUT, 9)
        self.assertEqual(rt.record_model_receipt(one, "bar-1", timeout), "reported")
        overage = replace(timeout, call_index=2, failure=None, estimated_nano_usd=11)
        self.assertEqual(rt.record_model_receipt(one, "bar-2", overage), "overage")
        first = rt.model_recovery_evidence(sid, limit=1)
        self.assertEqual(first["entries"][0]["receipt_status"], "reported")
        self.assertEqual(first["entries"][0]["failure"], "timeout")
        self.assertEqual(first["entries"][0]["estimated_nano_usd"], 9)
        self.assertIsNotNone(first["next_after"])
        with connect(DSN) as db:
            db.execute(
                "INSERT INTO agents_journal (session_id, kind, payload) VALUES (%s, 'model_reserved', %s::jsonb)",
                (sid, json.dumps({"version": 1, "observation_id": "legacy-bar", "config": owner, "amount": 10})),
            )
        before = rt.journal(sid)
        command = [sys.executable, "-m", "apps.agents.operator", "--session", sid, "--confirm-paper-only"]
        env = {**os.environ, "QBT_AGENTS_DSN": DSN}
        page = json.loads(subprocess.check_output(
            [*command, "model-recovery-evidence", "--after", str(first["next_after"])], env=env, text=True,
        ))
        self.assertGreater(page["journal_through_seq"], first["journal_through_seq"])
        self.assertEqual(page["journal_through_seq"], before[-1]["seq"])
        self.assertIsNone(page["next_after"])
        over, legacy = page["entries"]
        self.assertEqual((over["receipt_status"], over["estimated_nano_usd"], over["input_tokens"],
                          over["output_tokens"]), ("overage", 11, 5, 2))
        journal_receipt = next(row for row in before if row["seq"] == over["receipt_seq"])
        self.assertEqual(journal_receipt["payload"]["observation_id"], over["observation_id"])
        self.assertEqual(journal_receipt["recorded_at"].astimezone(timezone.utc).isoformat(),
                         over["receipt_recorded_at"])
        self.assertEqual((legacy["epoch_relation"], legacy["receipt_seq"], legacy["receipt_recorded_at"]),
                         ("legacy", None, None))
        checkpoint = ["journal", "--through-seq", str(page["journal_through_seq"])]
        pin = json.loads(subprocess.check_output([*command, *checkpoint], env=env, text=True))
        subprocess.check_call([*command, *checkpoint, "--expected-sha256", pin["sha256"]], env=env)
        self.assertEqual(rt.journal(sid), before)

    def test_receipt_overage_is_latched_before_the_decision_is_written(self):
        rt = PaperRuntime(DSN)
        rt.initialize()
        sid = uuid4().hex
        rt.create_session(sid, SessionConfig("AAPL", D(1000), D(300)))
        one = rt.claim(sid, "worker-one")
        owner = "a" * 64
        policy = (owner, 10, 5, 50)
        self.assertTrue(rt.reserve_model_call(one, "bar-1", *policy))
        receipt = Receipt(1, "openai", "fixture", owner, "c" * 64, 1, 10, 5, 2, Failure.USAGE_EXCEEDED, 11)
        self.assertEqual(rt.record_model_receipt(one, "bar-1", receipt), "overage")
        self.assertEqual(rt.status(sid)["pause_reason"], "model_usage_exceeded")
        self.assertFalse(rt.observation_seen(sid, "bar-1"))
        rt.release(one)  # Simulate exit before run_cycle can record the HOLD.
        rt.set_paused(sid, False)  # Operator resume does not clear spend evidence.
        two = rt.claim(sid, "worker-two")
        self.assertFalse(rt.reserve_model_call(two, "bar-2", *policy))
        report = rt.model_budget_status(sid)
        self.assertEqual(report["overages"], 1)
        self.assertEqual(report["model_stop_reason"], "overage")
        self.assertEqual(rt.status(sid)["model_stop_reason"], "overage")

    def test_known_overage_cannot_cross_the_lease_but_stops_replacement_calls(self):
        rt = PaperRuntime(DSN)
        rt.initialize()
        sid = uuid4().hex
        rt.create_session(sid, SessionConfig("AAPL", D(1000), D(300)))
        one = rt.claim(sid, "worker-one")
        owner = "a" * 64
        policy = (owner, 10, 5, 50)
        self.assertTrue(rt.reserve_model_call(one, "bar-1", *policy))
        overage = Receipt(1, "openai", "fixture", owner, "c" * 64, 1, 10, 5, 2, Failure.USAGE_EXCEEDED, 11)
        rt.release(one)
        two = rt.claim(sid, "worker-two")
        with self.assertRaises(LeaseLost):
            rt.record_model_receipt(one, "bar-1", overage)
        with self.assertRaisesRegex(GuardError, "lease epoch"):
            rt.record_model_receipt(two, "bar-1", overage)
        self.assertFalse(rt.reserve_model_call(two, "bar-2", *policy))
        report = rt.model_budget_status(sid)
        self.assertEqual((report["reserved_nano_usd"], report["overages"],
                          report["unresolved_prior_epoch"]), (10, 0, 1))

    def test_timeout_remains_unknown_after_late_provider_response_and_blocks_same_lease(self):
        rt = PaperRuntime(DSN)
        rt.initialize()
        sid, account = uuid4().hex, uuid4().hex
        rt.create_session(sid, SessionConfig("AAPL", D(1000), D(300), paper_account_id=account))
        now = datetime.now(timezone.utc)
        release, finished = Event(), Event()
        calls = []
        model = "gpt-4o-mini-2024-07-18"

        def transport(*_args):
            calls.append(1)
            release.wait(5)
            finished.set()
            return HttpResponse(200, json.dumps({
                "model": model, "usage": {"prompt_tokens": 4000, "completion_tokens": 80},
                "choices": [{"finish_reason": "stop",
                             "message": {"content": '{"action":"target_weight","weight":"0.25"}'}}],
            }).encode())

        gateway = ModelGateway(ModelConfig("openai", model, 2048, 64, 10, 10, 3, 100000,
                                           timeout_seconds=0.05), "fixture", transport=transport)
        bar = Bar(now - timedelta(seconds=2), D(100), D(100))
        market = DecisionInput("AAPL", bar, 0, D(100), D(99), now, True)
        lease = rt.claim(sid, "worker-one")
        try:
            result = run_cycle(rt, lease, object(), gateway, market, PaperBalances(account, D(1000), D(0)),
                               RiskLimits(D("0.5"), D(1), D("0.01")), now=now)
            self.assertEqual((result.state, result.reason), ("hold", "provider_failure"))
        finally:
            release.set()
        self.assertTrue(finished.wait(5))
        self.assertFalse(rt.reserve_model_call(lease, "later", *gateway.persistent_budget))
        receipt, = (r["payload"] for r in rt.journal(sid) if r["kind"] == "model_receipt")
        self.assertEqual((receipt["status"], receipt["failure"], receipt["estimated_nano_usd"]),
                         ("usage_unknown", "timeout", None))
        self.assertEqual(calls, [1])
        report = rt.model_budget_status(sid)
        self.assertEqual(report["timeouts"], 1)
        self.assertEqual(report["model_stop_reason"], "timeout_usage_unknown")
        self.assertEqual(rt.status(sid)["model_stop_reason"], "timeout_usage_unknown")
        self.assertFalse(rt.status(sid)["orders"])

    def test_quota_exhaustion_is_read_only_operator_evidence_not_a_pause(self):
        rt = PaperRuntime(DSN)
        rt.initialize()
        sid, account = uuid4().hex, uuid4().hex
        rt.create_session(sid, SessionConfig("AAPL", D(1000), D(300), paper_account_id=account))
        lease = rt.claim(sid, "worker-one")
        now = datetime.now(timezone.utc)
        policy = ("a" * 64, 10, 1, 100)

        class BudgetedFixture:
            persistent_budget = policy

            def decide(self, _snapshot):
                raise AssertionError("exhausted admission must never send a provider request")

        self.assertTrue(rt.reserve_model_call(lease, "earlier", *policy))
        receipt = Receipt(1, "openai", "fixture", policy[0], "c" * 64, 1, 10, 1, 1, None, 2)
        self.assertEqual(rt.record_model_receipt(lease, "earlier", receipt), "reported")
        market = DecisionInput("AAPL", Bar(now - timedelta(seconds=2), D(100), D(100)), 1, D(100), D(99), now, True)
        result = run_cycle(rt, lease, object(), BudgetedFixture(), market, PaperBalances(account, D(1000), D(0)),
                           RiskLimits(D("0.5"), D(1), D("0.01")), now=now)
        self.assertEqual((result.state, result.reason), ("hold", "provider_failure"))
        before = rt.journal(sid)
        for action in ("status", "model-budget"):
            raw = subprocess.check_output(
                [sys.executable, "-m", "apps.agents.operator", "--session", sid, "--confirm-paper-only", action],
                env={**os.environ, "QBT_AGENTS_DSN": DSN}, text=True,
            )
            self.assertEqual(json.loads(raw)["model_stop_reason"], "budget_exhausted")
        self.assertFalse(rt.status(sid)["paused"])
        self.assertEqual(rt.model_stop_reason(sid), "budget_exhausted")
        self.assertEqual(rt.model_budget_status(sid)["reserved_nano_usd"], 10)
        self.assertEqual(rt.journal(sid), before)

    def test_gateway_preflight_is_counted_as_not_sent(self):
        rt = PaperRuntime(DSN)
        rt.initialize()
        sid = uuid4().hex
        rt.create_session(sid, SessionConfig("AAPL", D(1000), D(300)))
        lease = rt.claim(sid, "worker-one")
        now = datetime.now(timezone.utc)
        gateway = ModelGateway(ModelConfig("openai", "gpt-4o-mini-2024-07-18", 2048, 64, 10, 10, 3, 100000,
                                           max_request_bytes=32), "fixture", transport=self.fail)
        self.assertTrue(rt.reserve_model_call(lease, "bar-1", *gateway.persistent_budget))
        response = gateway.decide(Snapshot("AAPL", 0, Bar(now, D(100), D(100)), D(1000), D(0), D(1000)))
        self.assertEqual(response.receipt.failure, Failure.REQUEST_TOO_LARGE)
        self.assertEqual(rt.record_model_receipt(lease, "bar-1", response.receipt), "not_sent")
        report = rt.model_budget_status(sid)
        self.assertEqual((report["not_sent"], report["unmatched_receipts"], report["priced_receipts"]), (1, 0, 0))
        self.assertEqual(report["reserved_nano_usd"], gateway.persistent_budget[1])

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
        receipt, = (r["payload"] for r in journal if r["kind"] == "model_receipt")
        self.assertEqual((receipt["status"], receipt["input_tokens"], receipt["output_tokens"],
                          receipt["estimated_nano_usd"]), ("reported", 130, 15, 28500))
