"""Cross-component tests of the trusted policy/venue boundary."""

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from types import SimpleNamespace
from unittest import TestCase

from apps.agents.cycle import DecisionInput, PaperBalances, RiskLimits, run_cycle
from apps.agents.paper import Bar, Proposal
from apps.agents.runtime import GuardError, Lease, LeaseLost, ModelStopReason
from apps.agents.venue_contract import OrderIntent


class FakeRuntime:
    def __init__(self):
        self.sent = []
        self.pending = None
        self.decisions = {}
        self.snapshot = {
            "config": {"symbol": "BTC/USD", "paper_account_id": "paper-a", "max_observation_age_seconds": 120},
            "cash": D("1000"),
            "position": D("0"),
            "paused": False,
            "orders": [],
        }

    def status(self, sid):
        return self.snapshot

    def active_status(self, sid):
        active = [o for o in self.snapshot["orders"] if o.get("state") in ("queued", "uncertain", "open")]
        return {**self.snapshot, "active_orders": active}

    def order(self, sid, cid):
        return next((o for o in self.snapshot["orders"] if o.get("client_id") == cid), None)

    def order_status(self, sid, cid):
        return {**self.snapshot, "order": self.order(sid, cid)}

    def reconcile(self, lease, venue):
        pass

    def reconcile_balances(self, lease, cash, qty):
        return (cash, qty) == (self.snapshot["cash"], self.snapshot["position"])

    def observation_seen(self, sid, oid):
        return oid in self.decisions

    def record_decision(self, lease, obs, intent, state, reason):
        self.decisions[obs.id] = (state, reason, intent)

    def queue(self, lease, obs, side, qty, price, intent, *, quote_deadline):
        self.pending = OrderIntent("fixture", self.snapshot["config"]["symbol"], side, qty, price, quote_deadline)
        self.decisions[obs.id] = ("queued", "approved", intent)
        return self.pending.client_order_id

    def dispatch_one(self, lease, venue, *, only_client_id):
        assert only_client_id == self.pending.client_order_id
        self.sent.append(self.pending)
        self.snapshot["orders"] = [{"client_id": self.pending.client_order_id, "state": "filled"}]
        return self.pending.client_order_id


class Policy:
    def __init__(self, value):
        self.value = value
        self.calls = 0

    def propose(self, snap):
        self.calls += 1
        return self.value


class CycleTests(TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 4, tzinfo=timezone.utc)
        self.runtime = FakeRuntime()
        self.market = DecisionInput("BTC/USD", Bar(self.now - timedelta(seconds=2), D("98"), D("100")),
                                    0, D("100"), D("99"), self.now - timedelta(seconds=1), True)
        self.lease = Lease("session", "worker-a", 1)
        self.limits = RiskLimits(D("0.5"), D("0.01"), D("0.01"))
        self.account = PaperBalances("paper-a", D("1000"), D("0"))

    def run_with(self, provider, market=None, account=None):
        return run_cycle(self.runtime, self.lease, object(), provider, market or self.market,
                         account or self.account, self.limits, now=self.now)

    def test_paper_allocation_and_idempotence(self):
        p = Policy({"action": "target_weight", "weight": "0.4"})
        self.assertEqual(self.run_with(p).state, "queued")
        expected_quote_deadline = self.market.quote_time + timedelta(seconds=self.limits.quote_age_seconds)
        self.assertEqual(self.runtime.sent, [OrderIntent("fixture", "BTC/USD", "buy", D(4), D(100),
                                                         expected_quote_deadline)])
        self.assertEqual(self.run_with(p).reason, "already_decided")
        self.assertEqual(p.calls, 1)

    def test_canceled_during_dispatch_is_not_reported_as_approved(self):
        def cancel(_lease, _venue, *, only_client_id):
            self.assertEqual(only_client_id, "fixture")
            self.runtime.snapshot["orders"] = [
                {"client_id": "fixture", "state": "canceled", "cancel_reason": "paused_before_submit"},
            ]
            return None

        self.runtime.dispatch_one = cancel
        result = self.run_with(Policy({"action": "target_weight", "weight": "0.4"}))
        self.assertEqual((result.state, result.reason), ("skipped", "paused_before_submit"))

    def test_no_dispatch_distinguishes_queued_active_and_terminal_states(self):
        for state, paused, expected in (
            ("queued", False, ("waiting", "not_submitted")),
            ("queued", True, ("waiting", "paused")),
            ("open", False, ("skipped", "already_open")),
            ("filled", False, ("skipped", "already_filled")),
            ("uncertain", True, ("skipped", "reconciliation_required")),
            ("uncertain", False, ("skipped", "reconciliation_required")),
            ("rejected", False, ("reject", "venue_rejected")),
        ):
            with self.subTest(state=state, paused=paused):
                self.runtime = FakeRuntime()

                def no_dispatch(_lease, _venue, *, only_client_id, state=state, paused=paused):
                    self.assertEqual(only_client_id, "fixture")
                    self.runtime.snapshot.update(orders=[{"client_id": "fixture", "state": state}], paused=paused)

                self.runtime.dispatch_one = no_dispatch
                result = self.run_with(Policy({"action": "target_weight", "weight": "0.4"}))
                self.assertEqual((result.state, result.reason), expected)

    def test_dispatch_id_is_not_confirmation_of_success(self):
        for state, paused, needs_reconcile, expected in (
            ("uncertain", True, False, ("skipped", "reconciliation_required")),
            ("uncertain", False, False, ("skipped", "reconciliation_required")),
            ("open", True, True, ("skipped", "reconciliation_required")),
            ("rejected", False, False, ("reject", "venue_rejected")),
        ):
            with self.subTest(state=state, paused=paused):
                self.runtime = FakeRuntime()

                def attempt(_lease, _venue, *, only_client_id, state=state,
                            paused=paused, needs_reconcile=needs_reconcile):
                    self.runtime.snapshot.update(orders=[{
                        "client_id": only_client_id, "state": state, "reconcile_needed": needs_reconcile,
                    }], paused=paused)
                    return only_client_id

                self.runtime.dispatch_one = attempt
                result = self.run_with(Policy({"action": "target_weight", "weight": "0.4"}))
                self.assertEqual((result.state, result.reason), expected)

    def test_closed_stale_identity_and_mismatch_fail_before_provider(self):
        p = Policy({"action": "hold"})
        self.assertEqual(self.run_with(p, replace(self.market, market_open=False)).reason, "market_closed")
        stale = replace(self.market, quote_time=self.now - timedelta(minutes=3))
        self.assertEqual(self.run_with(p, stale).reason, "stale_or_future_data")
        self.assertEqual(self.run_with(p, account=replace(self.account, cash=D("900"))).reason, "balance_mismatch")
        with self.assertRaises(GuardError):
            self.run_with(p, account=replace(self.account, account_id="another-paper-account"))
        self.assertEqual(p.calls, 0)
        self.assertEqual(self.runtime.sent, [])

    def test_bad_output_holds_without_retaining_body(self):
        p = Policy({"secret": "not for journal", "action": "unknown"})
        self.assertEqual(self.run_with(p).reason, "provider_failure")
        self.assertNotIn("not for journal", repr(self.runtime.decisions))
        self.assertEqual(self.runtime.sent, [])

    def test_unexpected_provider_error_retains_only_safe_type(self):
        class BrokenPolicy:
            def propose(self, snapshot):
                raise TypeError("private response body or token")

        self.assertEqual(self.run_with(BrokenPolicy()).reason, "provider_failure")
        intent = next(iter(self.runtime.decisions.values()))[2]
        self.assertIs(intent["provider_failed"], True)
        self.assertEqual(intent["provider_failure_type"], "TypeError")
        self.assertNotIn("private response body or token", repr(intent))
        self.assertEqual(self.runtime.sent, [])

    def test_missing_model_reservation_is_not_reported_as_provider_error(self):
        class Gateway:
            persistent_budget = ("a" * 64, 10, 10, 100)

            def decide(self, snapshot):
                raise AssertionError("model called without a reservation")

        def lease_lost(*_args):
            raise LeaseLost

        self.runtime.reserve_model_call_with_reason = lease_lost
        with self.assertRaises(LeaseLost):
            self.run_with(Gateway())
        self.assertFalse(self.runtime.decisions)

    def test_typed_model_admission_denial_records_hold_without_attempting_provider(self):
        calls = []

        class Gateway:
            persistent_budget = ("a" * 64, 10, 10, 100)

            def decide(self, snapshot):
                calls.append(snapshot)
                raise AssertionError("model called after a denied reservation")

        for denial in (*ModelStopReason, "not_eligible"):
            with self.subTest(denial=denial):
                self.runtime = FakeRuntime()
                self.runtime.reserve_model_call_with_reason = lambda *_args, denial=denial: denial
                self.runtime.record_model_receipt = self.fail
                result = self.run_with(Gateway())
                self.assertEqual((result.state, result.reason), ("hold", "provider_failure"))
                _, _, intent = next(iter(self.runtime.decisions.values()))
                self.assertTrue(intent["provider_budget_denied"])
                if isinstance(denial, ModelStopReason):
                    self.assertEqual(intent["model_stop_reason"], denial.value)
                else:
                    self.assertNotIn("model_stop_reason", intent)
                self.assertFalse(self.runtime.sent)
        self.assertFalse(calls)

    def test_guarded_receipt_failure_always_records_hold_instead_of_proposal(self):
        class Gateway:
            persistent_budget = ("a" * 64, 10, 10, 100)

            def decide(self, snapshot):
                return SimpleNamespace(
                    proposal=Proposal(D("0.25")),
                    receipt=SimpleNamespace(failure=None),
                )

        for status, reason in (("overage", "model_usage_exceeded"), ("unmatched", "provider_failure"),
                               ("usage_unknown", "provider_failure"), ("not_sent", "provider_failure")):
            with self.subTest(status=status):
                self.runtime = FakeRuntime()
                self.runtime.reserve_model_call_with_reason = lambda *_args: None
                self.runtime.record_model_receipt = lambda *args, status=status: status
                result = self.run_with(Gateway())
                self.assertEqual((result.state, result.reason), ("hold", reason))
                _, _, intent = next(iter(self.runtime.decisions.values()))
                self.assertEqual((intent["action"], intent["provider_receipt_status"]), ("hold", status))
                self.assertFalse(self.runtime.sent)

    def test_guarded_decide_error_keeps_unsettled_reservation(self):
        class Gateway:
            persistent_budget = ("a" * 64, 10, 10, 100)

            def decide(self, snapshot):
                raise ValueError("private")

        self.runtime.reserve_model_call_with_reason = lambda *_args: None
        self.runtime.record_model_receipt = self.fail
        result = self.run_with(Gateway())
        self.assertEqual((result.state, result.reason), ("hold", "provider_failure"))
        self.assertNotIn("private", repr(self.runtime.decisions))

    def test_price_shock_does_not_increase_allowed_weight(self):
        p = Policy({"action": "target_weight", "weight": "0.5"})
        r = self.run_with(p, replace(self.market, buy_limit=D("110")))
        self.assertEqual(r.reason, "estimated_fill_weight_cap")
        self.assertEqual(self.runtime.sent, [])

    def test_recovered_outbox_does_not_send_on_another_tick(self):
        self.runtime.snapshot["orders"] = [{"state": "queued"}]
        p = Policy({"action": "hold"})
        self.assertEqual(self.run_with(p).reason, "outbox_or_order_pending")
        self.assertEqual(p.calls, 0)
        self.assertEqual(self.runtime.sent, [])
