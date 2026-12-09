"""Offline and real PostgreSQL integration tests for the paper runtime."""

import json
import os
import subprocess
import sys
import unittest
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from io import StringIO
from unittest.mock import patch
from uuid import uuid4
from zoneinfo import ZoneInfo

from apps.agents import operator
from apps.agents.runtime import GuardError, LeaseLost, Observation, PaperRuntime, SessionConfig
from apps.agents.venue_contract import VenueOrder, VenueUnavailable

D = Decimal
DSN = os.getenv("QBT_AGENTS_TEST_DSN")


class FakeVenue:
    def __init__(self):
        self.orders = {}
        self.submissions = []
        self.failure = None
        self.cancellations = []

    def submit(self, order):
        self.submissions.append(order.client_order_id)
        self.orders[order.client_order_id] = VenueOrder(
            order.client_order_id, order.symbol, "open", D(0), venue_order_id="test-" + order.client_order_id,
        )
        if self.failure:
            raise self.failure
        return self.orders[order.client_order_id]

    def lookup(self, client_order_id, symbol):
        if client_order_id in self.orders:
            return self.orders[client_order_id]
        return None

    def cancel(self, client_order_id, symbol):
        self.cancellations.append(client_order_id)
        if self.failure:
            raise self.failure
        result = replace(self.orders[client_order_id], status="canceled")
        self.orders[client_order_id] = result
        return result

    def fill(self, client_id, status, quantity, average=None):
        self.orders[client_id] = replace(
            self.orders[client_id],
            status=status,
            filled_quantity=D(quantity),
            average_fill_price=D(average) if average is not None else None,
        )


class RuntimePolicyTests(unittest.TestCase):
    def test_observation_deadline_uses_elapsed_time_across_clock_change(self):
        local = ZoneInfo("Europe/Madrid")
        observed = datetime(2026, 10, 25, 2, 59, tzinfo=local)
        later = datetime(2026, 10, 25, 2, 0, tzinfo=local, fold=1)
        session = {"db_now": later, "config": {"max_observation_age_seconds": 120}}
        self.assertTrue(PaperRuntime._fresh(session, observed))
        self.assertEqual(PaperRuntime._observation_deadline(session, observed),
                         datetime(2026, 10, 25, 1, 1, tzinfo=timezone.utc))

    def test_operator_reconcile_rejects_cancel_only_cli_flags(self):
        for flag in (["--dry-run"], ["--confirm-cancel", "client"]):
            with self.subTest(flag=flag), redirect_stderr(StringIO()) as error:
                with self.assertRaises(SystemExit) as exc:
                    operator.main(["--session", "session", "--confirm-paper-only", "reconcile", "client",
                                   "--operator", "ops", *flag])
                self.assertEqual(exc.exception.code, 2)
                self.assertIn("unrecognized arguments", error.getvalue())

    def test_fixed_precision_and_account_ownership(self):
        conf = SessionConfig("BTC/USD", D("100.01"), D("20.012"), paper_account_id="sandbox-A")
        self.assertEqual(conf.snapshot()["paper_account_id"], "sandbox-A")
        self.assertNotIn("paper_account_id", replace(conf, paper_account_id=None).snapshot())
        for amount in (D("NaN"), D("Infinity"), D("-1"), D("0.0000000000001")):
            with self.subTest(amount=amount), self.assertRaises(GuardError):
                replace(conf, cash=amount).snapshot()

    def test_order_age_limit_is_opt_in_and_bounded(self):
        conf = SessionConfig("BTC/USD", D("100"), D("20"))
        self.assertNotIn("max_open_order_age_seconds", conf.snapshot())
        self.assertEqual(replace(conf, max_open_order_age_seconds=60).snapshot()["max_open_order_age_seconds"], 60)
        for age in (False, 0, 1.5, 604801):
            with self.subTest(age=age), self.assertRaises(GuardError):
                replace(conf, max_open_order_age_seconds=age).snapshot()

    def test_exact_cumulative_fill_and_order_limit(self):
        session = {"config": {"symbol": "BTC/USD"}, "cash": D("100"), "position": D(0)}
        row = dict(client_id="sample", side="buy", quantity=D("5"), limit_price=D("20"),
                   filled=D(0), notional=D(0), venue_id=None)
        result = VenueOrder("sample", "BTC/USD", "partially_filled", D("1.234567890123"), D("19.900000000001"))
        state, filled, amount, cash, pos = PaperRuntime._validated_fill(session, row, result)
        self.assertEqual((state, filled, pos), ("open", result.filled_quantity, result.filled_quantity))
        self.assertEqual(amount, D("24.567901013448934567890123"))
        self.assertEqual(cash, D("75.432098986551065432109877"))
        with self.assertRaises(GuardError):
            PaperRuntime._validated_fill(session, row, replace(result, average_fill_price=D("20.01")))


@unittest.skipUnless(DSN, "set QBT_AGENTS_TEST_DSN to an isolated disposable PostgreSQL database")
class RuntimePostgresTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.runtime = PaperRuntime(DSN)
        cls.runtime.initialize()

    def setUp(self):
        self.sid = uuid4().hex
        self.runtime.create_session(self.sid, SessionConfig("BTC/USD", D("100"), D("100")))
        self.lease = self.runtime.claim(self.sid, "worker-one")
        self.venue = FakeVenue()

    def obs(self, name="closed-1", *, ago=0):
        return Observation(name, datetime.now(timezone.utc) - timedelta(seconds=ago), {"close": "20"})

    def queue(self, qty, *, side="buy", price="20", observation=None):
        return self.runtime.queue(self.lease, observation or self.obs(), side, D(qty), D(price))

    def expire(self):
        with self.runtime._transaction() as db:
            db.execute("UPDATE agents_session SET lease_until=clock_timestamp() WHERE session_id=%s", (self.sid,))

    def test_idempotent_reservation_pause_and_immutable_config(self):
        self.runtime.create_session(self.sid, SessionConfig("BTC/USD", D("100"), D("100")))
        with self.assertRaises(GuardError):
            self.runtime.create_session(self.sid, SessionConfig("BTC/USD", D("101"), D("100")))
        obs = self.obs()
        cid = self.queue("4", observation=obs)
        self.assertEqual(self.queue("4", observation=obs), cid)
        self.assertTrue(cid.isalnum())
        self.assertLessEqual(len(cid), 32)
        with self.assertRaises(GuardError):
            self.queue("3", observation=obs)
        with self.assertRaises(GuardError):
            self.queue("2", observation=self.obs("closed-2"))
        self.runtime.set_paused(self.sid, True)
        self.assertIsNone(self.runtime.dispatch_one(self.lease, self.venue))
        self.assertEqual(self.venue.submissions, [])
        self.runtime.set_paused(self.sid, False)
        self.assertEqual(self.runtime.dispatch_one(self.lease, self.venue), cid)

    def test_dedicated_paper_account_cannot_be_shared(self):
        key = "paper-" + uuid4().hex
        config = SessionConfig("BTC/USD", D("100"), D("100"), paper_account_id=key)
        self.runtime.create_session(self.sid + "A", config)
        self.runtime.create_session(self.sid + "A", config)
        with self.assertRaises(GuardError):
            self.runtime.create_session(self.sid + "B", config)

    def test_non_execution_decision_is_idempotent_and_fenced(self):
        obs = self.obs()
        self.assertFalse(self.runtime.observation_seen(self.sid, obs.id))
        self.runtime.record_decision(self.lease, obs, {"action": "hold"}, "hold", "provider_timeout")
        self.runtime.record_decision(self.lease, obs, {"action": "hold"}, "hold", "provider_timeout")
        self.assertTrue(self.runtime.observation_seen(self.sid, obs.id))
        with self.assertRaises(GuardError):
            self.queue("1", observation=obs)
        with self.assertRaises(GuardError):
            self.runtime.record_decision(self.lease, obs, {"action": "hold"}, "hold", "different")
        self.assertEqual([x["kind"] for x in self.runtime.journal(self.sid)].count("decision"), 1)

    def test_worker_takeover_fences_previous_epoch(self):
        with self.assertRaises(LeaseLost):
            self.runtime.claim(self.sid, "worker-two")
        cid = self.queue("4")
        self.expire()
        successor = self.runtime.claim(self.sid, "worker-two")
        self.runtime.heartbeat(successor)
        with self.assertRaises(LeaseLost):
            self.runtime.dispatch_one(self.lease, self.venue)
        with self.assertRaises(LeaseLost):
            self.runtime.heartbeat(self.lease)
        self.assertEqual(self.runtime.dispatch_one(successor, self.venue), cid)
        self.runtime.release(successor)
        with self.assertRaises(LeaseLost):
            self.runtime.reconcile(successor, self.venue)

    def test_restart_failure_counter_pauses_after_five(self):
        for expected in range(1, 7):
            with self.runtime.worker_run(self.sid) as worker:
                worker.failure_reason = "test_failure"
            status = self.runtime.status(self.sid)
            self.assertEqual(status["consecutive_failures"], min(expected, 5))
            self.assertEqual(status["paused"], expected >= 5)
            self.assertFalse(status["worker_active"])
        self.assertEqual(status["pause_reason"], "repeated_failures")
        with self.runtime.worker_run(self.sid):
            pass
        self.assertEqual(self.runtime.status(self.sid)["consecutive_failures"], 5)
        self.runtime.set_paused(self.sid, False)
        status = self.runtime.status(self.sid)
        self.assertFalse(status["paused"])
        self.assertEqual(status["consecutive_failures"], 0)

    def test_worker_brake_preserves_stronger_pause(self):
        for reason in ("balance_mismatch", "venue_mismatch"):
            with self.subTest(reason=reason):
                with self.runtime._transaction() as db:
                    self.runtime._pause(db, self.sid, reason)
                for _ in range(5):
                    with self.runtime.worker_run(self.sid) as worker:
                        worker.failure_reason = "test_failure"
                status = self.runtime.status(self.sid)
                self.assertEqual(status["pause_reason"], reason)
                self.assertEqual(status["consecutive_failures"], 5)
                with self.assertRaisesRegex(GuardError, "reconcile uncertainty"):
                    self.runtime.set_paused(self.sid, False)

    def test_contending_worker_does_not_count_or_clear_an_active_run(self):
        with self.runtime.worker_run(self.sid):
            with (
                self.assertRaisesRegex(LeaseLost, "already running"),
                PaperRuntime(DSN).worker_run(self.sid),
            ):
                self.fail("contender acquired the worker lock")
            self.assertTrue(self.runtime.status(self.sid)["worker_active"])
        status = self.runtime.status(self.sid)
        self.assertFalse(status["worker_active"])
        self.assertEqual(status["consecutive_failures"], 0)

    def test_unclean_restart_counts_before_the_next_tick(self):
        # A separate worker dies without any Python cleanup after committing
        # its running marker. PostgreSQL releases its advisory lock on exit.
        with self.runtime.worker_run(self.sid):
            pass
        for _ in range(4):
            with self.runtime.worker_run(self.sid) as worker:
                worker.failure_reason = "test_failure"
        child = subprocess.run(
            [sys.executable, "-c",
             "import os, sys; from apps.agents.runtime import PaperRuntime\n"
             "with PaperRuntime(os.environ['QBT_AGENTS_TEST_DSN']).worker_run(sys.argv[1]): os._exit(73)",
             self.sid],
            timeout=10,
        )
        self.assertEqual(child.returncode, 73)
        self.assertTrue(self.runtime.status(self.sid)["worker_active"])
        with self.runtime.worker_run(self.sid):
            status = self.runtime.status(self.sid)
            self.assertTrue(status["paused"])
            self.assertEqual(status["pause_reason"], "repeated_failures")
            self.assertEqual(status["consecutive_failures"], 5)
        self.assertFalse(self.runtime.status(self.sid)["worker_active"])
        failures = [r["payload"]["reason"] for r in self.runtime.journal(self.sid) if r["kind"] == "worker_failure"]
        self.assertEqual(failures, ["test_failure"] * 4 + ["unclean_restart"])

    def test_crash_after_accept_recovers_without_resubmit(self):
        cid = self.queue("4")
        self.venue.failure = RuntimeError("simulate abrupt worker death after venue accepted")
        with self.assertRaises(RuntimeError):
            self.runtime.dispatch_one(self.lease, self.venue)
        self.assertEqual(self.runtime.status(self.sid)["orders"][0]["state"], "uncertain")
        self.expire()
        lease = self.runtime.claim(self.sid, "replacement")
        self.assertIsNone(self.runtime.dispatch_one(lease, self.venue))
        self.assertEqual(self.runtime.reconcile(lease, self.venue), 1)
        self.assertEqual(self.runtime.status(self.sid)["orders"][0]["state"], "open")
        self.assertEqual(self.venue.submissions, [cid])

    def test_ambiguous_dispatch_not_found_stays_paused(self):
        cid = self.queue("4")
        self.venue.failure = VenueUnavailable("mock timeout")
        self.assertEqual(self.runtime.dispatch_one(self.lease, self.venue), cid)
        original = self.venue.orders.pop(cid)
        self.assertEqual(self.runtime.reconcile(self.lease, self.venue), 0)
        self.assertTrue(self.runtime.status(self.sid)["paused"])
        with self.assertRaises(GuardError):
            self.runtime.set_paused(self.sid, False)
        self.venue.orders[cid] = original
        self.assertEqual(self.runtime.reconcile(self.lease, self.venue), 1)
        self.runtime.set_paused(self.sid, False)
        self.assertIsNone(self.runtime.dispatch_one(self.lease, self.venue))
        self.assertEqual(self.venue.submissions, [cid])

    def test_fill_reconciliation_ignores_duplicates_and_out_of_order_snapshots(self):
        cid = self.queue("4")
        self.runtime.dispatch_one(self.lease, self.venue)
        self.venue.fill(cid, "partially_filled", "2", "19")
        self.runtime.reconcile(self.lease, self.venue)
        self.runtime.reconcile(self.lease, self.venue)
        self.venue.fill(cid, "open", "0")
        self.runtime.reconcile(self.lease, self.venue)
        status = self.runtime.status(self.sid)
        self.assertEqual((status["cash"], status["position"]), (D("62"), D("2")))
        with self.assertRaises(GuardError):
            self.queue("2", observation=self.obs("too-much"))
        self.venue.fill(cid, "filled", "4", "19.5")
        self.runtime.reconcile(self.lease, self.venue)
        self.runtime.reconcile(self.lease, self.venue)
        status = self.runtime.status(self.sid)
        self.assertEqual((status["cash"], status["position"]), (D("22"), D("4")))
        sell = self.queue("3", side="sell", observation=self.obs("sell"))
        with self.assertRaises(GuardError):
            self.queue("2", side="sell", observation=self.obs("sell-overlap"))
        self.assertTrue(self.runtime.cancel_order(self.lease, sell, self.venue))

    def test_balance_and_venue_mismatch_fail_closed(self):
        cid = self.queue("3")
        self.runtime.dispatch_one(self.lease, self.venue)
        self.assertFalse(self.runtime.reconcile_balances(self.lease, D("99"), D("0")))
        with self.assertRaises(GuardError):
            self.runtime.set_paused(self.sid, False)
        self.assertTrue(self.runtime.reconcile_balances(self.lease, D("100"), D("0")))
        self.runtime.set_paused(self.sid, False)
        self.venue.orders[cid] = replace(self.venue.orders[cid], symbol="OTHER")
        self.assertEqual(self.runtime.reconcile(self.lease, self.venue), 0)
        self.assertEqual(self.runtime.status(self.sid)["pause_reason"], "venue_mismatch")
        self.assertIsNone(self.runtime.dispatch_one(self.lease, self.venue))

    def test_open_order_lookup_failure_and_ambiguous_cancel_keep_pause(self):
        cid = self.queue("3")
        self.runtime.dispatch_one(self.lease, self.venue)
        original = self.venue.orders.pop(cid)
        self.runtime.reconcile(self.lease, self.venue)
        with self.assertRaises(GuardError):
            self.runtime.set_paused(self.sid, False)
        self.venue.orders[cid] = original
        self.runtime.reconcile(self.lease, self.venue)
        self.runtime.set_paused(self.sid, False)
        self.runtime.set_paused(self.sid, True)
        self.venue.failure = VenueUnavailable("timeout")
        self.assertFalse(self.runtime.cancel_order(self.lease, cid, self.venue))
        with self.assertRaises(GuardError):
            self.runtime.set_paused(self.sid, False)
        self.venue.failure = None
        self.runtime.reconcile(self.lease, self.venue)
        self.assertTrue(self.runtime.cancel_order(self.lease, cid, self.venue))
        self.runtime.set_paused(self.sid, False)
        self.assertEqual(self.runtime.status(self.sid)["orders"][0]["state"], "canceled")

    def _kill_dispatch_after_commit(self, commits):
        code = """
import os
import sys
from contextlib import contextmanager
from apps.agents.runtime import Lease, PaperRuntime

runtime = PaperRuntime(os.environ["QBT_AGENTS_TEST_DSN"])
original = runtime._transaction
remaining = int(sys.argv[1])

@contextmanager
def die_after_commit():
    global remaining
    with original() as db:
        yield db
    remaining -= 1
    if not remaining:
        os._exit(73)

runtime._transaction = die_after_commit
runtime.dispatch_one(Lease(sys.argv[2], sys.argv[3], int(sys.argv[4])), venue=None)
"""
        rc = subprocess.run(
            [sys.executable, "-c", code, str(commits), self.sid, self.lease.owner, str(self.lease.epoch)],
            check=False,
        ).returncode
        self.assertEqual(rc, 73)

    def test_operator_resolves_prepared_order_after_process_death_without_retry(self):
        cid = self.queue("5")
        self._kill_dispatch_after_commit(1)
        journal = self.runtime.journal(self.sid)
        self.assertEqual([e["kind"] for e in journal], ["session_created", "queued", "dispatch_prepared"])
        self.assertEqual(journal[-1]["payload"],
                         {"version": 1, "client_order_id": cid, "lease_epoch": self.lease.epoch})
        self.expire()
        lease = self.runtime.claim(self.sid, "successor")
        with self.runtime._transaction() as db:
            self.assertEqual(self.runtime._reservations(db, self.sid), (D(100), D(0)))
        with self.assertRaises(GuardError):
            self.runtime.operator_resolve_unsent(lease, cid, operator="ops")
        with patch.object(self.venue, "lookup", side_effect=AssertionError("no venue lookup for preparation")):
            self.assertEqual(self.runtime.reconcile(lease, self.venue), 0)
        self.assertEqual(self.runtime.status(self.sid)["pause_reason"], "dispatch_not_authorized")
        self.runtime.release(lease)
        env = {**os.environ, "QBT_AGENTS_DSN": DSN}
        env.pop("QBT_ALPACA_PAPER_KEY", None)
        env.pop("QBT_ALPACA_PAPER_SECRET", None)
        cmd = [sys.executable, "-m", "apps.agents.operator", "--session", self.sid, "--confirm-paper-only",
               "resolve-unsent", cid, "--operator", "ops", "--confirm-unsent"]
        bad = subprocess.run([*cmd, "other"], env=env, capture_output=True, check=False)
        self.assertEqual(bad.returncode, 2)
        good = subprocess.run([*cmd, cid], env=env, capture_output=True, check=True)
        recovered = json.loads(good.stdout)
        self.assertTrue(recovered["paused"])
        self.assertEqual(recovered["state"], "canceled")
        events = self.runtime.journal(self.sid)
        prepare = next(e for e in events if e["kind"] == "dispatch_prepared")
        self.assertEqual(recovered["preparation_seq"], prepare["seq"])
        self.assertEqual(events[-1]["payload"]["operator"], "ops")
        self.assertEqual(events[-1]["payload"]["reason"], "never_authorized")
        self.assertNotIn("dispatch_marked", [e["kind"] for e in events])
        self.assertEqual(self.runtime.status(self.sid)["orders"][0]["cancel_reason"], "never_authorized")
        with self.runtime._transaction() as db:
            self.assertEqual(self.runtime._reservations(db, self.sid), (D(0), D(0)))
        now = self.runtime.claim(self.sid, "new-worker")
        self.runtime.operator_set_paused(self.sid, False, operator="ops")
        self.assertIsNone(self.runtime.dispatch_one(now, self.venue))
        fresh = self.runtime.queue(now, self.obs("later"), "buy", D(5), D(20))
        self.assertNotEqual(fresh, cid)
        self.assertEqual(self.runtime.dispatch_one(now, self.venue), fresh)
        self.assertEqual(self.venue.submissions, [fresh])
        clean = self.runtime.operator_reconcile_order(now, cid, self.venue, operator="ops")
        self.assertEqual(clean["outcome"], "resolved_unsent_no_report")
        before = self.runtime.status(self.sid)
        self.venue.orders[cid] = VenueOrder(cid, "BTC/USD", "filled", D(5), D(20))
        late = self.runtime.operator_reconcile_order(now, cid, self.venue, operator="ops")
        self.assertEqual((late["confirmed"], late["outcome"]), (False, "unexpected_venue_report"))
        after = self.runtime.status(self.sid)
        self.assertEqual(after["pause_reason"], "venue_mismatch")
        self.assertEqual((after["cash"], after["position"]), (before["cash"], before["position"]))
        self.assertEqual(self.venue.submissions, [fresh])
        self.venue.orders.pop(cid)
        self.assertEqual(self.runtime.operator_reconcile_order(now, cid, self.venue, operator="ops")["outcome"],
                         "resolved_unsent_no_report")
        with self.assertRaises(GuardError):
            self.runtime.operator_set_paused(self.sid, False, operator="ops")
        self.assertEqual(self.runtime.status(self.sid)["pause_reason"], "venue_mismatch")

    def test_prepared_order_with_missing_evidence_quarantines_without_broker_io(self):
        cid = self.queue("5")
        self._kill_dispatch_after_commit(1)
        self.expire()
        lease = self.runtime.claim(self.sid, "successor")
        with self.runtime._transaction() as db:
            db.execute("DELETE FROM agents_journal WHERE session_id=%s AND kind='dispatch_prepared'", (self.sid,))
        with patch.object(self.venue, "lookup", side_effect=AssertionError("no lookup for corrupt preparation")):
            result = self.runtime.operator_reconcile_order(lease, cid, self.venue, operator="ops")
        self.assertEqual((result["confirmed"], result["outcome"]), (False, "dispatch_evidence_mismatch"))
        self.assertFalse(self.runtime.reconcile_balances(lease, D(0), D(0)))
        self.assertEqual(self.runtime.status(self.sid)["pause_reason"], "dispatch_evidence_mismatch")
        with self.assertRaisesRegex(GuardError, "not provably unsent"):
            self.runtime.operator_resolve_unsent(lease, cid, operator="ops")
        with self.assertRaises(GuardError):
            self.runtime.operator_set_paused(self.sid, False, operator="ops")
        with self.runtime._transaction() as db:
            self.assertEqual(self.runtime._reservations(db, self.sid), (D(100), D(0)))
        self.assertEqual(self.venue.submissions, [])

    def test_operator_refuses_authorized_order_after_process_death_and_missing_lookup(self):
        cid = self.queue("5")
        self._kill_dispatch_after_commit(2)
        self.expire()
        lease = self.runtime.claim(self.sid, "successor")
        self.assertEqual(self.runtime.reconcile(lease, self.venue), 0)
        with self.assertRaisesRegex(GuardError, "not provably unsent"):
            self.runtime.operator_resolve_unsent(lease, cid, operator="ops")
        with self.assertRaises(GuardError):
            self.runtime.operator_set_paused(self.sid, False, operator="ops")
        with self.runtime._transaction() as db:
            self.assertEqual(self.runtime._reservations(db, self.sid), (D(100), D(0)))
        # Losing the audit marker alone must not make an authorized row recoverable.
        with self.runtime._transaction() as db:
            db.execute("DELETE FROM agents_journal WHERE session_id=%s AND kind='dispatch_marked'", (self.sid,))
        with self.assertRaisesRegex(GuardError, "not provably unsent"):
            self.runtime.operator_resolve_unsent(lease, cid, operator="ops")
        self.assertEqual(self.runtime.status(self.sid)["pause_reason"], "dispatch_uncertain")
        self.assertEqual(self.venue.submissions, [])

    def test_known_unsent_pause_releases_reservation_without_submission(self):
        cid = self.queue("5")
        transaction = self.runtime._transaction
        intercepted = False

        @contextmanager
        def interleave():
            nonlocal intercepted
            with transaction() as db:
                yield db
            if not intercepted:
                intercepted = True
                self.runtime.set_paused(self.sid, True)

        with patch.object(self.runtime, "_transaction", interleave):
            self.assertIsNone(self.runtime.dispatch_one(self.lease, self.venue))
        self.assertEqual(self.venue.submissions, [])
        status = self.runtime.status(self.sid)
        self.assertTrue(status["paused"])
        self.assertEqual(status["orders"][0]["state"], "canceled")
        self.assertIsNone(status["oldest_active_order"])
        entry = self.runtime.journal(self.sid)[-1]
        self.assertEqual((entry["kind"], entry["payload"]["client_order_id"]), ("dispatch_unmarked", cid))
        self.runtime.set_paused(self.sid, False)
        new = self.queue("5", observation=self.obs("after-pause"))
        self.assertNotEqual(new, cid)
        self.assertEqual(self.runtime.dispatch_one(self.lease, self.venue), new)
        self.assertEqual(self.venue.submissions, [new])

    def ttl_session(self):
        self.sid = uuid4().hex
        self.runtime.create_session(self.sid, SessionConfig("BTC/USD", D("100"), D("100"),
                                                           max_open_order_age_seconds=60))
        self.lease = self.runtime.claim(self.sid, "ttl-worker")
        return self.queue("5")

    def mark_old(self, cid):
        with self.runtime._transaction() as db:
            db.execute(
                "UPDATE agents_journal SET recorded_at=clock_timestamp()-interval '61 seconds' "
                "WHERE session_id=%s AND kind='dispatch_marked' AND payload->>'client_order_id'=%s",
                (self.sid, cid),
            )

    def test_reconcile_cancels_stale_open_order_once_and_releases_only_remainder(self):
        cid = self.ttl_session()
        self.runtime.dispatch_one(self.lease, self.venue)
        self.venue.fill(cid, "partially_filled", "2", "20")
        self.runtime.reconcile(self.lease, self.venue)
        self.assertEqual(self.venue.cancellations, [])
        self.mark_old(cid)
        self.assertGreaterEqual(self.runtime.status(self.sid)["oldest_active_order"]["age_seconds"], 60)
        self.runtime.reconcile(self.lease, self.venue)
        self.runtime.reconcile(self.lease, self.venue)
        status = self.runtime.status(self.sid)
        self.assertEqual((status["cash"], status["position"]), (D(60), D(2)))
        self.assertEqual(status["orders"][0]["state"], "canceled")
        self.assertEqual(self.venue.cancellations, [cid])
        events = self.runtime.journal(self.sid)
        attempt = next(x for x in events if x["kind"] == "ttl_cancel")
        terminal = next(x for x in events if x["kind"] == "venue_update" and x["payload"]["state"] == "canceled")
        self.assertGreater(terminal["seq"], attempt["seq"])
        self.assertEqual(status["orders"][0]["canceled_at"], terminal["recorded_at"])
        self.assertEqual(status["orders"][0]["cancel_reason"], "venue_reported")
        self.assertEqual([x["kind"] for x in self.runtime.journal(self.sid)].count("ttl_cancel"), 1)
        self.assertIsNotNone(self.queue("3", observation=self.obs("after-cancel")))

    def test_ambiguous_ttl_never_retries_automatically_and_remains_paused(self):
        cid = self.ttl_session()
        self.runtime.dispatch_one(self.lease, self.venue)
        self.mark_old(cid)
        self.venue.failure = VenueUnavailable("timeout")
        self.runtime.reconcile(self.lease, self.venue)
        self.assertEqual(self.runtime.status(self.sid)["pause_reason"], "cancel_uncertain")
        with self.assertRaises(GuardError):
            self.runtime.set_paused(self.sid, False)
        self.venue.failure = None
        self.expire()
        successor = self.runtime.claim(self.sid, "ttl-replacement")
        self.runtime.reconcile(successor, self.venue)
        self.assertTrue(self.runtime.status(self.sid)["paused"])
        self.assertEqual(self.runtime.status(self.sid)["orders"][0]["state"], "open")
        self.runtime.set_paused(self.sid, False)
        self.runtime.reconcile(successor, self.venue)
        self.assertEqual(self.venue.cancellations, [cid])
        self.assertTrue(self.runtime.cancel_order(successor, cid, self.venue, operator="reviewer"))

    def test_operator_pause_before_ttl_send_does_not_consume_attempt(self):
        cid = self.ttl_session()
        self.runtime.dispatch_one(self.lease, self.venue)
        self.mark_old(cid)
        transaction = self.runtime._transaction
        intercepted = False

        @contextmanager
        def interleave():
            nonlocal intercepted
            with transaction() as db:
                yield db
            if not intercepted:
                with transaction() as db:
                    marked = db.execute(
                        "SELECT 1 FROM agents_journal WHERE session_id=%s AND kind='ttl_cancel'",
                        (self.sid,),
                    ).fetchone()
                if marked is not None:
                    intercepted = True
                    self.runtime.set_paused(self.sid, True)

        with patch.object(self.runtime, "_transaction", interleave):
            self.runtime.reconcile(self.lease, self.venue)
        self.assertTrue(intercepted)
        self.assertEqual(self.venue.cancellations, [])
        self.assertEqual(self.runtime.status(self.sid)["pause_reason"], "operator")
        self.assertFalse(self.runtime.status(self.sid)["orders"][0]["reconcile_needed"])
        self.assertEqual(self.runtime.journal(self.sid)[-1]["kind"], "ttl_cancel_skipped")
        self.runtime.reconcile(self.lease, self.venue)
        self.assertEqual(self.venue.cancellations, [])

        self.runtime.set_paused(self.sid, False)
        self.runtime.reconcile(self.lease, self.venue)
        self.runtime.reconcile(self.lease, self.venue)
        self.assertEqual(self.venue.cancellations, [cid])
        self.assertEqual(self.runtime.status(self.sid)["orders"][0]["state"], "canceled")
        self.assertEqual([x["kind"] for x in self.runtime.journal(self.sid)].count("ttl_cancel"), 2)

    def test_ttl_marker_survives_crash_after_cancel_request(self):
        cid = self.ttl_session()
        self.runtime.dispatch_one(self.lease, self.venue)
        self.mark_old(cid)
        self.venue.failure = RuntimeError("simulate crash while waiting for the cancel acknowledgment")
        with self.assertRaises(RuntimeError):
            self.runtime.reconcile(self.lease, self.venue)
        self.assertTrue(self.runtime.status(self.sid)["orders"][0]["reconcile_needed"])
        self.assertEqual(self.venue.cancellations, [cid])
        self.venue.failure = None
        self.expire()
        successor = self.runtime.claim(self.sid, "ttl-recovery")
        self.runtime.reconcile(successor, self.venue)
        self.assertEqual(self.runtime.status(self.sid)["pause_reason"], "cancel_uncertain")
        self.venue.fill(cid, "canceled", "0")
        self.runtime.reconcile(successor, self.venue)
        self.assertEqual(self.runtime.status(self.sid)["orders"][0]["state"], "canceled")
        self.assertEqual(self.venue.cancellations, [cid])

    def test_paper_poll_can_reach_next_closed_bar_after_ttl_cancel(self):
        from apps.agents.paper_poll import poll_once
        from apps.agents.tests.test_paper_recovery import Hold, SimulatedVenue, Source

        class Venue(SimulatedVenue):
            def cancel(self, client_order_id, symbol):
                self.calls.append("cancel")
                self.order = replace(self.order, status="canceled")
                return self.order

        self.sid = uuid4().hex
        venue = Venue(uuid4().hex)
        self.runtime.create_session(self.sid, SessionConfig("AAPL", D(1000), D(300),
                                                           paper_account_id=venue.paper_account_id,
                                                           max_open_order_age_seconds=60))
        self.lease = self.runtime.claim(self.sid, "paper-poll")
        cid = self.queue("1", price="100")
        self.runtime.dispatch_one(self.lease, venue)
        self.mark_old(cid)
        policy = Hold()
        result = poll_once(self.runtime, self.lease, venue, Source(), policy, max_weight=D("0.5"))
        self.assertEqual(result.reason, "policy_hold")
        self.assertEqual(policy.calls, 1)
        self.assertEqual(venue.calls.count("cancel"), 1)
        self.assertEqual(self.runtime.status(self.sid)["orders"][0]["state"], "canceled")

    def test_status_uses_queue_then_same_dispatch_evidence_as_ttl(self):
        cid = self.ttl_session()
        with self.runtime._transaction() as db:
            db.execute(
                "UPDATE agents_journal SET recorded_at=clock_timestamp()-interval '90 seconds' "
                "WHERE session_id=%s AND kind='queued' AND payload->>'client_order_id'=%s",
                (self.sid, cid),
            )
        active = self.runtime.status(self.sid)["oldest_active_order"]
        self.assertEqual((active["client_id"], active["state"], active["age_since"]), (cid, "queued", "queued"))
        self.assertGreaterEqual(active["age_seconds"], 90)
        self.runtime.reconcile(self.lease, self.venue)
        self.assertEqual(self.venue.cancellations, [])
        self.runtime.dispatch_one(self.lease, self.venue)
        active = self.runtime.status(self.sid)["oldest_active_order"]
        self.assertEqual((active["state"], active["age_since"]), ("open", "dispatch_marked"))
        self.assertLess(active["age_seconds"], 60)
        self.runtime.reconcile(self.lease, self.venue)
        self.assertEqual(self.venue.cancellations, [])
        self.mark_old(cid)
        self.assertGreaterEqual(self.runtime.status(self.sid)["oldest_active_order"]["age_seconds"], 60)
        self.runtime.reconcile(self.lease, self.venue)
        self.assertEqual(self.venue.cancellations, [cid])
        self.assertIsNone(self.runtime.status(self.sid)["oldest_active_order"])

    def test_missing_dispatch_evidence_does_not_fall_back_to_queued_or_market_age(self):
        cid = self.ttl_session()
        self.runtime.dispatch_one(self.lease, self.venue)
        with self.runtime._transaction() as db:
            db.execute(
                "DELETE FROM agents_journal WHERE session_id=%s AND kind='dispatch_marked' "
                "AND payload->>'client_order_id'=%s", (self.sid, cid),
            )
        active = self.runtime.status(self.sid)["oldest_active_order"]
        self.assertEqual(active["state"], "open")
        self.assertIsNone(active["age_since"])
        self.assertIsNone(active["age_seconds"])
        self.runtime.reconcile(self.lease, self.venue)
        self.assertEqual(self.venue.cancellations, [])

    def test_ttl_is_disabled_without_configuration(self):
        cid = self.queue("4")
        self.runtime.dispatch_one(self.lease, self.venue)
        self.mark_old(cid)
        self.runtime.reconcile(self.lease, self.venue)
        self.assertEqual(self.venue.cancellations, [])

    def test_operator_pause_and_dry_run_work_while_worker_owns_lease(self):
        cid = self.queue("4")
        argv = ["--session", self.sid, "--confirm-paper-only"]
        initial = self.runtime.journal(self.sid)
        with patch.dict(os.environ, {"QBT_AGENTS_DSN": DSN}), patch.object(operator, "AlpacaPaper") as venue:
            with redirect_stdout(StringIO()) as output:
                self.assertEqual(operator.main([*argv, "cancel", cid, "--operator", "ops", "--dry-run"]), 0)
                self.assertEqual(json.loads(output.getvalue())["action"], "local_cancel")
            self.assertEqual(self.runtime.journal(self.sid), initial)
            self.assertEqual(operator.main([*argv, "cancel", cid, "--operator", "ops", "--confirm-cancel", "other"]), 2)
            self.assertEqual(self.runtime.journal(self.sid), initial)
            with redirect_stdout(StringIO()):
                self.assertEqual(operator.main([*argv, "pause", "--operator", "ops"]), 0)
                self.assertIsNone(self.runtime.dispatch_one(self.lease, self.venue))
                self.assertEqual(operator.main([*argv, "resume", "--operator", "ops"]), 0)
            venue.assert_not_called()
        self.assertEqual([x["payload"]["action"] for x in self.runtime.journal(self.sid)
                          if x["kind"] == "operator_action"], ["pause", "resume"])

    def test_anchored_journal_prefix_survives_append_but_detects_mutation(self):
        self.queue("1")
        argv = ["--session", self.sid, "--confirm-paper-only", "journal"]

        def journal(*args):
            with redirect_stdout(StringIO()) as out, patch.dict(os.environ, {"QBT_AGENTS_DSN": DSN}):
                code = operator.main([*argv, *args])
            return code, json.loads(out.getvalue()) if out.getvalue() else None

        code, checkpoint = journal()
        self.assertEqual(code, 0)
        anchor = ["--through-seq", str(checkpoint["through_seq"]), "--expected-sha256", checkpoint["sha256"]]
        self.runtime.set_paused(self.sid, True)
        self.assertEqual(journal(*anchor), (0, checkpoint))
        with self.runtime._transaction() as db:
            db.execute("UPDATE agents_journal SET payload=payload || jsonb_build_object('altered',true) "
                       "WHERE session_id=%s AND kind='queued'", (self.sid,))
        self.assertEqual(journal(*anchor), (2, None))

    def test_journal_rejects_sequence_owned_by_another_session(self):
        self.queue("1")
        other = self.sid + "-gap"
        self.runtime.create_session(other, SessionConfig("BTC/USD", D("100"), D("100")))
        gap = self.runtime.journal(other)[0]["seq"]
        self.runtime.set_paused(self.sid, True)
        seqs = [row["seq"] for row in self.runtime.journal(self.sid)]
        self.assertLess(seqs[0], gap)
        self.assertGreater(seqs[-1], gap)
        with patch.dict(os.environ, {"QBT_AGENTS_DSN": DSN}), redirect_stdout(StringIO()) as output:
            self.assertEqual(operator.main([
                "--session", self.sid, "--confirm-paper-only", "journal", "--through-seq", str(gap),
            ]), 2)
        self.assertEqual(output.getvalue(), "")

    def test_uncertain_order_blocks_second_order_even_with_available_assets(self):
        first = self.queue("1")
        self.venue.failure = VenueUnavailable("unknown outcome")
        self.runtime.dispatch_one(self.lease, self.venue)
        status = self.runtime.status(self.sid)
        self.assertEqual(status["orders"][0]["state"], "uncertain")
        with self.assertRaisesRegex(GuardError, "reconciliation"):
            self.queue("1", observation=self.obs("second"))
        self.assertEqual(self.venue.submissions, [first])

    def test_operator_pause_lock_timeout_leaves_no_audit_or_pause(self):
        from psycopg.errors import LockNotAvailable

        with self.runtime._transaction() as blocker:
            self.runtime._session(blocker, self.sid)
            with (
                patch("apps.agents.runtime._OPERATOR_LOCK_TIMEOUT", "30ms"),
                self.assertRaises(LockNotAvailable),
            ):
                self.runtime.operator_set_paused(self.sid, True, operator="ops")
        self.assertFalse(self.runtime.status(self.sid)["paused"])
        self.assertNotIn("operator_action", [event["kind"] for event in self.runtime.journal(self.sid)])

    def test_queue_rejects_second_active_order_even_when_assets_are_available(self):
        first = self.queue("1")
        for state in ("queued", "open"):
            with self.subTest(state=state):
                with self.assertRaisesRegex(GuardError, "active order"):
                    self.queue("1", observation=self.obs("second"))
                if state == "queued":
                    self.runtime.dispatch_one(self.lease, self.venue)
        self.assertTrue(self.runtime.cancel_order(self.lease, first, self.venue))
        order = self.runtime.status(self.sid)["orders"][0]
        self.assertEqual(order["cancel_reason"], "venue_reported")
        self.assertIsNotNone(order["canceled_at"])
        self.assertNotEqual(self.queue("1", observation=self.obs("second")), first)

    def test_operator_cli_cancel_queued_and_status_then_pause_resume(self):
        cid = self.queue("4")
        self.runtime.release(self.lease)
        env = {**os.environ, "QBT_AGENTS_DSN": DSN}
        command = [sys.executable, "-m", "apps.agents.operator", "--session", self.sid, "--confirm-paper-only"]

        def run(*args):
            result = subprocess.run([*command, *args], env=env, capture_output=True, text=True, check=True)
            return json.loads(result.stdout)

        self.assertEqual(run("status")["oldest_active_order"]["client_id"], cid)
        self.assertTrue(run("pause", "--operator", "incident-owner")["paused"])
        self.assertTrue(run("cancel", cid, "--operator", "incident-owner", "--confirm-cancel", cid)["canceled"])
        self.assertFalse(run("resume", "--operator", "incident-owner")["paused"])
        self.assertIsNone(run("status")["oldest_active_order"])
        kinds = [(x["kind"], x["payload"].get("operator")) for x in self.runtime.journal(self.sid)]
        self.assertEqual(kinds.count(("operator_action", "incident-owner")), 2)
        self.assertIn(("unsent_canceled", "incident-owner"), kinds)

    def test_operator_already_terminal_is_confirmed_noop_without_broker(self):
        ids = {}
        for state in ("filled", "rejected", "canceled"):
            cid = ids[state] = self.queue("1", observation=self.obs(state))
            self.runtime.dispatch_one(self.lease, self.venue)
            self.venue.fill(cid, state, "1" if state == "filled" else "0", "20" if state == "filled" else None)
            self.runtime.reconcile(self.lease, self.venue)
        self.runtime.release(self.lease)
        with patch.dict(os.environ, {"QBT_AGENTS_DSN": DSN}), patch.object(operator, "AlpacaPaper") as venue_factory:
            for state, cid in ids.items():
                with self.subTest(state=state), redirect_stdout(StringIO()) as output:
                    rc = operator.main(["--session", self.sid, "--confirm-paper-only", "cancel", cid,
                                        "--operator", "incident-owner", "--confirm-cancel", cid])
                    self.assertEqual(rc, 0)
                    self.assertEqual(json.loads(output.getvalue()), {
                        "client_order_id": cid, "state": state, "canceled": state == "canceled",
                        "outcome": "already_terminal",
                    })
            venue_factory.assert_not_called()
        self.assertEqual(self.venue.cancellations, [])
        noop_entries = [x["payload"] for x in self.runtime.journal(self.sid) if x["kind"] == "operator_action"]
        self.assertEqual({x["client_order_id"] for x in noop_entries}, set(ids.values()))
        self.assertTrue(all(x["result"] == "already_terminal" for x in noop_entries))

    def test_terminal_cancel_dry_run_is_noop_even_with_old_reconcile_flag(self):
        cid = self.queue("1")
        self.assertTrue(self.runtime.cancel_order(self.lease, cid))
        with self.runtime._transaction() as db:
            db.execute("UPDATE agents_order SET reconcile_needed=true WHERE client_id=%s", (cid,))
        journal = self.runtime.journal(self.sid)
        with (
            patch.dict(os.environ, {"QBT_AGENTS_DSN": DSN}),
            patch.object(operator, "AlpacaPaper") as venue,
            redirect_stdout(StringIO()) as output,
        ):
            self.assertEqual(operator.main(["--session", self.sid, "--confirm-paper-only", "cancel", cid,
                                            "--operator", "incident-owner", "--dry-run"]), 0)
            self.assertEqual(json.loads(output.getvalue())["action"], "noop")
            venue.assert_not_called()
        self.assertEqual(self.runtime.journal(self.sid), journal)

    def test_operator_terminal_fill_during_cancel_is_confirmed(self):
        cid = self.queue("1")
        self.runtime.dispatch_one(self.lease, self.venue)
        fill = replace(self.venue.orders[cid], status="filled", filled_quantity=D(1), average_fill_price=D(20))
        with patch.object(self.venue, "cancel", return_value=fill):
            result = self.runtime.operator_cancel_order(self.lease, cid, self.venue, operator="incident-owner")
        self.assertEqual((result.state, result.outcome, result.confirmed, result.canceled),
                         ("filled", "terminal_during_cancel", True, False))
        status = self.runtime.status(self.sid)
        self.assertEqual((status["cash"], status["position"], status["paused"]), (D(80), D(1), False))

    def test_operator_cancel_unconfirmed_uses_exit_three(self):
        self.sid = uuid4().hex
        self.runtime.create_session(self.sid, SessionConfig("BTC/USD", D("100"), D("100"),
                                                           paper_account_id=str(uuid4())))
        self.lease = self.runtime.claim(self.sid, "worker")
        cid = self.queue("1")
        self.runtime.dispatch_one(self.lease, self.venue)
        self.runtime.release(self.lease)
        self.venue.failure = VenueUnavailable("sensitive fixture")
        env = {"QBT_AGENTS_DSN": DSN, "QBT_ALPACA_PAPER_KEY": "fixture-key", "QBT_ALPACA_PAPER_SECRET": "fixture"}
        with patch.dict(os.environ, env), patch.object(operator, "AlpacaPaper", return_value=self.venue):
            with redirect_stdout(StringIO()) as output:
                rc = operator.main(["--session", self.sid, "--confirm-paper-only", "cancel", cid,
                                    "--operator", "incident-owner", "--confirm-cancel", cid])
        self.assertEqual(rc, 3)
        self.assertEqual(json.loads(output.getvalue()), {
            "client_order_id": cid, "state": "open", "canceled": False, "outcome": "unconfirmed",
        })
        self.assertEqual(self.runtime.status(self.sid)["pause_reason"], "cancel_uncertain")

        order = self.runtime.status(self.sid)["orders"][0]
        self.assertIsNone(order["canceled_at"])
        self.assertIsNone(order["cancel_reason"])
        self.assertIn("cancel_marked", [event["kind"] for event in self.runtime.journal(self.sid)])

    def test_cycle_reports_real_runtime_uncertain_dispatch_not_approved(self):
        from apps.agents.cycle import DecisionInput, PaperBalances, RiskLimits, run_cycle
        from apps.agents.paper import Bar

        class Target:
            def propose(self, _snapshot):
                return {"action": "target_weight", "weight": "0.5"}

        sid, account = uuid4().hex, uuid4().hex
        self.runtime.create_session(sid, SessionConfig("BTC/USD", D(100), D(100), paper_account_id=account))
        lease = self.runtime.claim(sid, "worker")
        now = datetime.now(timezone.utc)
        market = DecisionInput("BTC/USD", Bar(now - timedelta(seconds=2), D(20), D(20)),
                               1, D(20), D(20), now - timedelta(seconds=1), True)
        self.venue.failure = VenueUnavailable("unknown submission outcome")
        result = run_cycle(self.runtime, lease, self.venue, Target(), market, PaperBalances(account, D(100), D(0)),
                           RiskLimits(D("0.5"), D("0.01"), D("0.01")), now=now)
        self.assertEqual((result.state, result.reason), ("skipped", "reconciliation_required"))
        status = self.runtime.status(sid)
        self.assertEqual(status["orders"][0]["state"], "uncertain")
        self.assertTrue(status["paused"])
        self.assertEqual(self.venue.submissions, [result.client_order_id])

    def test_venue_cancel_before_local_crash_requires_terminal_reconciliation(self):
        cid = self.queue("1")
        self.runtime.dispatch_one(self.lease, self.venue)
        cancel = self.venue.cancel

        def cancel_then_crash(*args):
            cancel(*args)
            raise RuntimeError("simulate worker death after broker accepted the cancel")

        with patch.object(self.venue, "cancel", side_effect=cancel_then_crash), self.assertRaises(RuntimeError):
            self.runtime.operator_cancel_order(self.lease, cid, self.venue, operator="ops")
        self.assertEqual(self.venue.orders[cid].status, "canceled")
        order = self.runtime.status(self.sid)["orders"][0]
        self.assertEqual((order["state"], order["reconcile_needed"]), ("open", True))
        self.assertEqual((order["canceled_at"], order["cancel_reason"]), (None, None))
        with self.assertRaisesRegex(GuardError, "reconcile uncertainty"):
            self.runtime.set_paused(self.sid, False)
        self.expire()
        successor = self.runtime.claim(self.sid, "cancel-recovery")
        self.runtime.reconcile(successor, self.venue)
        order = self.runtime.status(self.sid)["orders"][0]
        self.assertEqual(order["state"], "canceled")
        self.assertIsNotNone(order["canceled_at"])
        self.assertEqual(order["cancel_reason"], "venue_reported")
        self.assertEqual(self.venue.cancellations, [cid])

    def test_operator_reconcile_missing_order_then_books_a_late_fill_once(self):
        sid = uuid4().hex
        account = str(uuid4())
        self.runtime.create_session(sid, SessionConfig("BTC/USD", D("100"), D("100"), paper_account_id=account,
                                                       max_open_order_age_seconds=1))
        lease = self.runtime.claim(sid, "worker")
        cid = self.runtime.queue(lease, self.obs(), "buy", D(4), D(20))
        self.venue.failure = VenueUnavailable("fixture accepted but acknowledgement was lost")
        self.assertEqual(self.runtime.dispatch_one(lease, self.venue), cid)
        delayed = self.venue.orders.pop(cid)
        self.runtime.release(lease)
        env = {"QBT_AGENTS_DSN": DSN, "QBT_ALPACA_PAPER_KEY": "fixture-key", "QBT_ALPACA_PAPER_SECRET": "fixture"}
        cmd = ["--session", sid, "--confirm-paper-only", "reconcile", cid, "--operator", "incident-owner"]

        def run():
            with redirect_stdout(StringIO()) as output:
                rc = operator.main(cmd)
            return rc, json.loads(output.getvalue())

        with (patch.dict(os.environ, env),
              patch.object(operator, "AlpacaPaper", return_value=self.venue) as adapter,
              patch.object(PaperRuntime, "_cancel_expired_order", side_effect=AssertionError("not a poll tick"))):
            rc, missing = run()
            self.assertEqual((rc, missing["outcome"], missing["state"]), (3, "lookup_missing", "uncertain"))
            state = self.runtime.status(sid)
            self.assertTrue(state["paused"])
            self.assertTrue(state["orders"][0]["reconcile_needed"])
            self.assertEqual((state["cash"], state["position"]), (D(100), D(0)))
            with self.assertRaises(GuardError):
                self.runtime.operator_set_paused(sid, False, operator="ops")
            with patch.object(self.venue, "lookup", side_effect=VenueUnavailable("fixture unavailable")):
                self.assertEqual((result := run())[0], 3)
                self.assertEqual(result[1]["outcome"], "lookup_unavailable")
            self.venue.orders[cid] = delayed
            self.venue.fill(cid, "filled", 4, 19)
            rc, filled = run()
            self.assertEqual((rc, filled["outcome"], filled["state"]), (0, "venue_terminal", "filled"))
            self.assertEqual(run()[1]["outcome"], "already_terminal")
        self.assertEqual(adapter.call_count, 3)
        adapter.assert_called_with("fixture-key", "fixture", expected_account_id=account)
        self.assertEqual((self.venue.submissions, self.venue.cancellations), ([cid], []))
        state = self.runtime.status(sid)
        self.assertEqual((state["cash"], state["position"], state["paused"]), (D(24), D(4), True))
        events = self.runtime.journal(sid)
        self.assertEqual(sum(event["kind"] == "venue_update" for event in events), 1)
        self.assertEqual(
            [(event["payload"]["operator"], event["payload"]["client_order_id"], event["payload"]["result"])
             for event in events if event["kind"] == "operator_action"],
            [("incident-owner", cid, result) for result in
             ("lookup_missing", "lookup_unavailable", "venue_terminal", "already_terminal")],
        )

    def test_operator_reconcile_does_not_query_queued_or_accept_wrong_venue_report(self):
        cid = self.queue("4")
        with patch.object(self.venue, "lookup") as lookup:
            with self.assertRaises(GuardError):
                self.runtime.operator_reconcile_order(self.lease, cid, self.venue, operator="ops")
            lookup.assert_not_called()
        self.venue.failure = VenueUnavailable("ambiguous")
        self.runtime.dispatch_one(self.lease, self.venue)
        self.venue.orders[cid] = replace(self.venue.orders[cid], symbol="ETH/USD")
        result = self.runtime.operator_reconcile_order(self.lease, cid, self.venue, operator="ops")
        self.assertFalse(result["confirmed"])
        self.assertEqual(result["outcome"], "venue_report_unconfirmed")
        self.assertEqual(self.runtime.status(self.sid)["pause_reason"], "venue_mismatch")
        self.assertEqual(self.venue.submissions, [cid])
        self.assertEqual(self.venue.cancellations, [])

    def test_operator_reconcile_unknown_and_inconsistent_terminal_stay_local(self):
        with patch.object(self.venue, "lookup") as lookup:
            with self.assertRaisesRegex(GuardError, "unknown order"):
                self.runtime.operator_reconcile_order(self.lease, "missing", self.venue, operator="ops")
            cid = self.queue("4")
            self.runtime.operator_cancel_order(self.lease, cid, operator="ops")
            with self.runtime._transaction() as db:
                db.execute("UPDATE agents_order SET reconcile_needed=true WHERE client_id=%s", (cid,))
            result = self.runtime.operator_reconcile_order(self.lease, cid, self.venue, operator="ops")
            self.assertEqual((result["confirmed"], result["outcome"]), (False, "terminal_reconciliation_required"))
            self.assertTrue(self.runtime.status(self.sid)["orders"][0]["reconcile_needed"])
            lookup.assert_not_called()

    def test_operator_reconcile_rechecks_open_order_without_booking_fill_twice(self):
        cid = self.queue("4")
        self.runtime.dispatch_one(self.lease, self.venue)
        self.venue.fill(cid, "partially_filled", 2, 19)
        with patch.object(self.venue, "lookup", wraps=self.venue.lookup) as lookup:
            for _ in range(2):
                result = self.runtime.operator_reconcile_order(self.lease, cid, self.venue, operator="ops")
                self.assertEqual((result["confirmed"], result["outcome"]), (True, "venue_open"))
        self.assertEqual(lookup.call_count, 2)
        events = self.runtime.journal(self.sid)
        self.assertEqual(sum(event["kind"] == "venue_update" and event["payload"]["filled_quantity"] == "2"
                             for event in events), 1)
        state = self.runtime.status(self.sid)
        self.assertEqual((state["cash"], state["position"]), (D(62), D(2)))
        self.assertEqual((self.venue.submissions, self.venue.cancellations), ([cid], []))

    def test_operator_open_cancel_uses_pinned_paper_account(self):
        self.sid = uuid4().hex
        account = str(uuid4())
        self.runtime.create_session(self.sid, SessionConfig("BTC/USD", D("100"), D("100"), paper_account_id=account))
        self.lease = self.runtime.claim(self.sid, "worker")
        cid = self.queue("4")
        self.runtime.dispatch_one(self.lease, self.venue)
        self.runtime.release(self.lease)
        env = {"QBT_AGENTS_DSN": DSN, "QBT_ALPACA_PAPER_KEY": "fixture-key", "QBT_ALPACA_PAPER_SECRET": "fixture"}
        with patch.dict(os.environ, env), patch.object(operator, "AlpacaPaper", return_value=self.venue) as adapter:
            with redirect_stdout(StringIO()) as output:
                rc = operator.main(["--session", self.sid, "--confirm-paper-only", "cancel", cid,
                                    "--operator", "incident-owner", "--confirm-cancel", cid])
        self.assertEqual(rc, 0)
        result = json.loads(output.getvalue())
        self.assertTrue(result["canceled"])
        self.assertEqual(result["outcome"], "canceled")
        adapter.assert_called_once_with("fixture-key", "fixture", expected_account_id=account)
        self.assertEqual(self.venue.cancellations, [cid])
        entry = next(i for i in self.runtime.journal(self.sid) if i["kind"] == "cancel_marked")
        self.assertEqual((entry["payload"]["operator"], entry["payload"]["client_order_id"]), ("incident-owner", cid))
        terminal = next(i for i in self.runtime.journal(self.sid)
                        if i["kind"] == "venue_update" and i["payload"]["state"] == "canceled")
        status = self.runtime.status(self.sid)["orders"][0]
        self.assertGreater(terminal["seq"], entry["seq"])
        self.assertEqual((status["canceled_at"], status["cancel_reason"]), (terminal["recorded_at"], "venue_reported"))

    def test_stale_data_at_queue_and_dispatch_never_reaches_venue(self):
        with self.assertRaises(GuardError):
            self.queue("1", observation=self.obs("stale", ago=180))
        with self.assertRaises(GuardError):
            self.queue("1", observation=self.obs("future", ago=-90))
        cid = self.queue("1")
        with self.runtime._transaction() as db:
            db.execute(
                "UPDATE agents_order SET observed_at=clock_timestamp()-interval '10 minutes' WHERE client_id=%s",
                (cid,),
            )
        self.assertIsNone(self.runtime.dispatch_one(self.lease, self.venue))
        self.assertEqual(self.runtime.status(self.sid)["orders"][0]["state"], "canceled")
        self.assertEqual(self.venue.submissions, [])


if __name__ == "__main__":
    unittest.main()
