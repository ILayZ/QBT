"""Regression cases for the paper polling worker and restart guards."""

import io
import json
import os
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase, skipUnless
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from apps.agents.alpaca import AlpacaPaper, ClosedBar, InstrumentRules, PaperCapabilities, QuoteSnapshot
from apps.agents.deploy.poll_fixture import update_heartbeat
from apps.agents.deploy.supervisor import healthy
from apps.agents.model_gateway import HttpResponse, ModelConfig, ModelGateway
from apps.agents.paper_poll import (
    EXIT_CONFIG,
    EXIT_SOFTWARE,
    EXIT_UNHEALTHY,
    main,
    make_poll_runtime,
    poll_once,
    run_polls,
)
from apps.agents.runtime import GuardError, LeaseLost, Observation, PaperRuntime, SessionConfig
from apps.agents.venue_contract import VenueOrder, VenueUnavailable

D = Decimal
DSN = os.getenv("QBT_AGENTS_TEST_DSN")


class SimulatedVenue:
    def __init__(self, account_id):
        self.paper_account_id = account_id
        self.cash, self.qty = D(1000), D(0)
        self.calls = []
        self.order = None
        self.settle_during_lookup = False
        self.clock_fault = False

    def equity_market_open(self):
        if self.clock_fault:
            raise VenueUnavailable("temporary clock failure")
        return True

    def probe(self, symbol):
        self.calls.append("balances")
        rules = InstrumentRules(symbol, "us_equity", D(1), D(1), None, "day")
        return PaperCapabilities(self.paper_account_id, self.cash, rules)

    def available_position(self, symbol):
        return self.qty

    def submit(self, order):
        self.calls.append("submit")
        self.order = VenueOrder(order.client_order_id, order.symbol, "open", D(0), venue_order_id="remote")
        return self.order

    def lookup(self, client_order_id, symbol):
        self.calls.append("lookup")
        if self.settle_during_lookup:
            self.order = VenueOrder(client_order_id, symbol, "filled", D(2), D(100), "remote")
            self.cash, self.qty = D(800), D(2)
        return self.order


class Hold:
    def __init__(self):
        self.calls = 0

    def propose(self, snapshot):
        self.calls += 1
        return {"action": "hold"}


class Source:
    def __init__(self):
        self.close_offset = 2

    def fetch_closed_bars(self, symbol, *, as_of, **_):
        end = as_of - timedelta(seconds=self.close_offset)
        bar = ClosedBar(symbol, end - timedelta(minutes=1), end, D(100), D(101), D(99), D(100), D(20))
        return SimpleNamespace(bars=[bar], next_page_token=None)

    def latest_quote(self, _symbol):
        return QuoteSnapshot(datetime.now(timezone.utc), D("99.99"), D(100))


@skipUnless(DSN, "requires disposable QBT_AGENTS_TEST_DSN")
class PaperRecoveryTests(TestCase):
    def setUp(self):
        self.rt = PaperRuntime(DSN)
        self.rt.initialize()
        self.sid = uuid4().hex
        self.venue = SimulatedVenue(uuid4().hex)
        self.rt.create_session(self.sid, SessionConfig(
            "AAPL", D(1000), D(300), paper_account_id=self.venue.paper_account_id,
        ))
        self.lease = self.rt.claim(self.sid, "worker-one")
        self.source = Source()

    def poll(self, policy):
        return poll_once(self.rt, self.lease, self.venue, self.source, policy, max_weight=D("0.5"))

    def open_order(self):
        self.rt.queue(
            self.lease, Observation("before-fill", datetime.now(timezone.utc), {}),
            "buy", D(2), D(100),
        )
        self.rt.dispatch_one(self.lease, self.venue)
        self.venue.calls.clear()

    def resolve_preparation(self, name):
        cid = self.rt.queue(
            self.lease, Observation(name, datetime.now(timezone.utc), {}), "buy", D(2), D(100),
        )
        transact = self.rt._transaction
        started = False

        @contextmanager
        def stop_after_prepare():
            nonlocal started
            if started:
                raise RuntimeError("interrupted after durable preparation")
            started = True
            with transact() as conn:
                yield conn

        with patch.object(self.rt, "_transaction", stop_after_prepare):
            with self.assertRaisesRegex(RuntimeError, "interrupted after durable preparation"):
                self.rt.dispatch_one(self.lease, self.venue)
        self.rt.set_paused(self.sid, True)
        self.rt.operator_resolve_unsent(self.lease, cid, operator="test-operator")
        self.rt.set_paused(self.sid, False)
        return cid

    def test_poll_automatically_quarantines_late_resolved_report_without_model_or_ledger_change(self):
        cid = self.resolve_preparation("prepared-then-resolved")
        hold = Hold()
        self.assertEqual(self.poll(hold).reason, "policy_hold")
        self.assertEqual(self.venue.calls, ["lookup", "balances"])
        watches = [event for event in self.rt.journal(self.sid) if event["kind"] == "resolved_unsent_watch"]
        self.assertEqual(watches[-1]["payload"]["outcome"], "resolved_unsent_no_report")

        # A successor respects the last committed watch result.
        self.rt.release(self.lease)
        self.rt = PaperRuntime(DSN)
        self.lease = self.rt.claim(self.sid, "worker-two")
        self.venue.order = VenueOrder(cid, "AAPL", "filled", D(2), D(100), "unexpected")
        self.venue.calls.clear()
        self.poll(hold)
        self.assertNotIn("lookup", self.venue.calls)
        with self.rt._transaction() as db:
            db.execute(
                "UPDATE agents_journal SET recorded_at=clock_timestamp()-interval '16 minutes' "
                "WHERE session_id=%s AND kind='resolved_unsent_watch'", (self.sid,),
            )

        before = self.rt.status(self.sid)
        model_calls = hold.calls
        self.venue.calls.clear()
        self.rt.release(self.lease)
        events = []
        self.assertEqual(run_polls(
            self.rt, self.sid, self.venue, self.source, hold, max_weight=D("0.5"),
            ticks=1, interval_seconds=60, emit=lambda line: events.append(json.loads(line)),
        ), 0)
        self.assertEqual([(event["event"], event["reason"]) for event in events],
                         [("tick_result", "venue_mismatch")])
        self.lease = self.rt.claim(self.sid, "verify-quarantine")
        self.assertEqual(self.venue.calls, ["lookup"])
        self.assertEqual(hold.calls, model_calls)
        after = self.rt.status(self.sid)
        self.assertEqual(after["pause_reason"], "venue_mismatch")
        self.assertEqual((after["cash"], after["position"], after["orders"]),
                         (before["cash"], before["position"], before["orders"]))
        watch = self.rt.journal(self.sid)[-1]
        self.assertEqual(
            watch["payload"], {"version": 1, "client_order_id": cid, "outcome": "unexpected_venue_report"},
        )

        self.venue.calls.clear()
        self.assertEqual(self.poll(hold).reason, "venue_mismatch")
        self.assertEqual(self.venue.calls, [])
        with self.assertRaises(GuardError):
            self.rt.set_paused(self.sid, False)

    def test_poll_quarantines_matching_alpaca_id_with_unusable_report(self):
        cid = self.resolve_preparation("prepared-for-alpaca-watch")
        account_id = self.venue.paper_account_id
        requests = []

        def transport(method, url, _headers, body):
            endpoint = urlsplit(url)
            self.assertEqual((method, endpoint.scheme, endpoint.netloc, body),
                             ("GET", "https", "paper-api.alpaca.markets", None))
            requests.append(endpoint.path)
            if endpoint.path == "/v2/account":
                return 200, json.dumps({"id": account_id}).encode()
            self.assertEqual(endpoint.path, "/v2/orders:by_client_order_id")
            self.assertEqual(parse_qs(endpoint.query), {"client_order_id": [cid]})
            return 200, json.dumps({"client_order_id": cid, "symbol": "MSFT"}).encode()

        self.venue = AlpacaPaper("fixture-key", "fixture-secret", transport=transport,
                                 expected_account_id=account_id)
        before = self.rt.status(self.sid)
        hold = Hold()
        self.assertEqual(self.poll(hold).reason, "venue_mismatch")
        self.assertEqual(requests, ["/v2/account", "/v2/orders:by_client_order_id"])
        self.assertEqual(hold.calls, 0)
        after = self.rt.status(self.sid)
        self.assertEqual((after["cash"], after["position"], after["orders"]),
                         (before["cash"], before["position"], before["orders"]))
        watch = self.rt.journal(self.sid)[-1]
        self.assertEqual(watch["kind"], "resolved_unsent_watch")
        self.assertEqual(watch["payload"]["outcome"], "unexpected_venue_report")

    def test_tombstone_watch_bounds_lookups_and_ignores_expired(self):
        ancient = self.resolve_preparation("aged")
        first = self.resolve_preparation("first-recent")
        second = self.resolve_preparation("second-recent")
        with self.rt._transaction() as db:
            db.execute(
                "UPDATE agents_journal SET recorded_at=clock_timestamp()-interval '25 hours' "
                "WHERE session_id=%s AND kind='dispatch_unmarked' AND payload->>'client_order_id'=%s",
                (self.sid, ancient),
            )
        watched = []

        def unavailable(cid, symbol):
            self.assertEqual(symbol, "AAPL")
            watched.append(cid)
            raise VenueUnavailable("private errors are not logged")

        with patch.object(self.venue, "lookup", side_effect=unavailable):
            self.poll(Hold())
            self.assertEqual(watched, [first])
            self.poll(Hold())
            self.assertEqual(watched, [first, second])
            self.poll(Hold())
        self.assertEqual(watched, [first, second])
        self.assertFalse(self.rt.status(self.sid)["paused"])
        watches = [event["payload"] for event in self.rt.journal(self.sid) if event["kind"] == "resolved_unsent_watch"]
        self.assertEqual([event["outcome"] for event in watches], ["lookup_unavailable", "lookup_unavailable"])
        self.assertNotIn("private errors", str(watches))

    def test_active_reconciliation_precedes_unavailable_tombstone_and_poll_stays_paused(self):
        resolved = self.resolve_preparation("resolved-before-active")
        self.open_order()
        active = self.venue.order.client_order_id
        self.rt.set_paused(self.sid, True)
        lookup = self.venue.lookup
        self.venue.settle_during_lookup = True

        def observe(cid, symbol):
            if cid == resolved:
                self.assertEqual(self.rt.active_status(self.sid)["position"], D(2))
                self.venue.calls.append("watch")
                raise VenueUnavailable("late report lookup timed out")
            self.assertEqual(cid, active)
            return lookup(cid, symbol)

        hold = Hold()
        with patch.object(self.venue, "lookup", side_effect=observe):
            self.assertEqual(self.poll(hold).reason, "paused")
        self.assertEqual(self.venue.calls, ["lookup", "watch"])
        self.assertEqual(hold.calls, 0)
        self.assertEqual(self.rt.status(self.sid)["pause_reason"], "operator")

    def test_fill_reconciles_before_latest_balance_read(self):
        self.open_order()
        self.venue.settle_during_lookup = True
        self.assertEqual(self.poll(Hold()).reason, "policy_hold")
        self.assertEqual(self.venue.calls, ["lookup", "balances"])
        self.assertFalse(self.rt.status(self.sid)["paused"])
        self.assertEqual(self.rt.status(self.sid)["cash"], D(800))

    def test_paused_balance_recovery_does_not_send_orders_or_auto_resume(self):
        hold = Hold()
        self.assertFalse(self.rt.reconcile_balances(self.lease, D(900), D(0)))
        self.venue.cash = D(900)
        self.assertEqual(self.poll(hold).reason, "paused")
        with self.assertRaises(GuardError):
            self.rt.set_paused(self.sid, False)
        self.venue.cash = D(1000)
        self.assertEqual(self.poll(hold).reason, "balance_reconciled")
        self.assertTrue(self.rt.status(self.sid)["paused"])
        self.assertEqual(hold.calls, 0)
        self.assertNotIn("submit", self.venue.calls)
        self.rt.set_paused(self.sid, False)
        self.assertEqual(self.poll(hold).reason, "policy_hold")
        self.assertEqual(hold.calls, 1)

    def test_unavailable_clock_keeps_poll_alive_and_reconciles_existing_fill(self):
        self.open_order()
        self.venue.settle_during_lookup = True
        self.venue.clock_fault = True
        hold = Hold()
        self.assertEqual(self.poll(hold).reason, "paper_or_market_data_unavailable")
        self.assertEqual(self.venue.calls, ["lookup"])
        self.assertEqual(self.rt.status(self.sid)["position"], D(2))
        self.assertEqual(hold.calls, 0)
        self.venue.clock_fault = False
        self.assertEqual(self.poll(hold).reason, "policy_hold")

    def test_reported_budget_breach_survives_gateway_restart(self):
        model = "gpt-4o-mini-2024-07-18"
        config = ModelConfig(
            provider="openai", model=model, input_token_cap=2048, output_token_cap=64,
            input_nano_usd_per_token=150, output_nano_usd_per_token=600, max_calls=5,
            max_reserved_nano_usd=10_000_000,
        )
        calls = []

        def provider(*_):
            calls.append(1)
            return HttpResponse(200, json.dumps({
                "model": model, "usage": {"prompt_tokens": 2500, "completion_tokens": 1},
                "choices": [{"finish_reason": "stop", "message": {"content": '{"action":"hold","weight":null}'}}],
            }).encode())

        self.assertEqual(
            self.poll(ModelGateway(config, "fixture", transport=provider)).reason, "model_usage_exceeded",
        )
        self.rt.release(self.lease)
        self.lease = self.rt.claim(self.sid, "replacement")
        self.source.close_offset = 3  # Different observation; not merely the duplicate-bar check.
        self.assertEqual(self.poll(ModelGateway(config, "fixture", transport=provider)).reason, "paused")
        self.assertEqual(calls, [1])
        self.assertNotIn("submit", self.venue.calls)
        decisions = [r["payload"] for r in self.rt.journal(self.sid) if r["kind"] == "decision"]
        self.assertEqual(decisions[0]["reason"], "model_usage_exceeded")
        self.assertEqual(decisions[0]["intent"]["provider_failure_reason"], "usage_exceeded")
        self.assertEqual(self.rt.status(self.sid)["pause_reason"], "model_usage_exceeded")
        self.rt.set_paused(self.sid, False)
        self.assertFalse(self.rt.status(self.sid)["paused"])


@skipUnless(DSN, "requires disposable QBT_AGENTS_TEST_DSN")
class PaperPollLoopTests(TestCase):
    def setUp(self):
        self.runtime = PaperRuntime(DSN)
        self.runtime.initialize()
        self.sid = uuid4().hex
        self.venue = SimulatedVenue(uuid4().hex)
        self.runtime.create_session(self.sid, SessionConfig(
            "AAPL", D(1000), D(300), paper_account_id=self.venue.paper_account_id,
        ))
        self.events = []
        self.sleeps = []
        self.policy = Hold()

    def run_ticks(self, *, failure_limit=5, sleeper=None):
        return run_polls(
            self.runtime, self.sid, self.venue, Source(), self.policy, max_weight=D("0.5"), ticks=3,
            interval_seconds=60, max_consecutive_failures=failure_limit,
            sleeper=sleeper or self.sleeps.append, emit=lambda line: self.events.append(json.loads(line)),
        )

    def test_live_worker_ticks_do_not_read_model_health_diagnostics(self):
        lease = self.runtime.claim(self.sid, "predecessor")
        self.assertTrue(self.runtime.reserve_model_call(lease, "orphaned-bar", "a" * 64, 10, 4, 100))
        self.runtime.release(lease)
        with patch.object(self.runtime, "model_stop_reason", side_effect=RuntimeError("diagnostic failed")) as read:
            self.assertEqual(self.run_ticks(), 0)
        read.assert_not_called()
        self.assertEqual([event["event"] for event in self.events], ["tick_result"] * 3)
        report = self.runtime.model_budget_status(self.sid)
        self.assertEqual(report["model_stop_reason"], "unresolved_prior_epoch")
        self.assertEqual(report["reserved_nano_usd"], 10)
        self.assertFalse(self.runtime.status(self.sid)["paused"])

    def test_venue_unavailable_on_tick_two_does_not_stop_tick_three(self):
        def sleep(delay):
            self.sleeps.append(delay)
            self.venue.clock_fault = len(self.sleeps) == 1

        self.assertEqual(self.run_ticks(sleeper=sleep), 0)
        self.assertEqual([x["tick"] for x in self.events], [1, 2, 3])
        self.assertEqual([x["event"] for x in self.events], ["tick_result", "tick_error", "tick_result"])
        self.assertEqual(self.events[1]["error_class"], "VenueUnavailable")
        self.assertEqual(self.sleeps, [60, 120])
        self.assertNotIn("temporary clock failure", repr(self.events))

    def test_database_operational_error_continues_without_logging_secret(self):
        from psycopg import OperationalError

        original = self.runtime.claim
        replies = [False, True, False]

        def claim(*args, **kwargs):
            if replies.pop(0):
                raise OperationalError("private DSN and passwords")
            return original(*args, **kwargs)

        with patch.object(self.runtime, "claim", side_effect=claim):
            self.assertEqual(self.run_ticks(), 0)
        self.assertEqual([x["tick"] for x in self.events], [1, 2, 3])
        self.assertEqual(self.events[1]["error_class"], "OperationalError")
        self.assertEqual(self.events[2]["event"], "tick_result")
        self.assertNotIn("private DSN and passwords", repr(self.events))

    def test_consecutive_failure_limit_exits_without_a_fourth_attempt(self):
        self.venue.clock_fault = True
        self.assertEqual(self.run_ticks(failure_limit=2), EXIT_UNHEALTHY)
        self.assertEqual([x["consecutive_failures"] for x in self.events], [1, 2])
        self.assertEqual(self.sleeps, [120])
        self.assertEqual(self.policy.calls, 0)
        self.assertFalse(self.runtime.status(self.sid)["orders"])

    def test_good_tick_followed_by_exception_does_not_forgive_crash_streak(self):
        def crash(_):
            raise RuntimeError("after successful tick")

        for expected in range(1, 6):
            with self.subTest(expected=expected):
                self.events.clear()
                self.assertEqual(self.run_ticks(sleeper=crash), EXIT_SOFTWARE)
                self.assertEqual(self.events[0]["event"], "tick_result")
                status = self.runtime.status(self.sid)
                self.assertEqual(status["consecutive_failures"], expected)
                self.assertEqual(status["paused"], expected == 5)
        self.assertEqual(status["pause_reason"], "repeated_failures")
        self.events.clear()
        calls = len(self.venue.calls)
        self.assertEqual(self.run_ticks(), 0)
        self.assertEqual({event["reason"] for event in self.events}, {"repeated_failures"})
        self.assertEqual(len(self.venue.calls), calls)

    def test_good_tick_followed_by_process_death_does_not_forgive_crash_streak(self):
        program = """
import os, sys
from apps.agents.tests.test_paper_recovery import Hold, PaperRuntime, SimulatedVenue, Source, D, run_polls
runtime = PaperRuntime(os.environ["QBT_AGENTS_TEST_DSN"])
run_polls(runtime, sys.argv[1], SimulatedVenue(sys.argv[2]), Source(), Hold(), max_weight=D("0.5"),
          ticks=2, interval_seconds=60, emit=lambda line: print(line, flush=True),
          sleeper=lambda _: os._exit(73))
"""
        for previous in range(5):
            with self.subTest(previous=previous):
                child = subprocess.run(
                    [sys.executable, "-c", program, self.sid, self.venue.paper_account_id],
                    capture_output=True, text=True, timeout=10,
                )
                self.assertEqual(child.returncode, 73, child.stderr)
                self.assertEqual(json.loads(child.stdout)["event"], "tick_result")
                status = self.runtime.status(self.sid)
                self.assertTrue(status["worker_active"])
                self.assertEqual(status["consecutive_failures"], previous)
        # A successor observes the fifth dead process before its first tick.
        self.assertEqual(self.run_ticks(), 0)
        status = self.runtime.status(self.sid)
        self.assertEqual(status["pause_reason"], "repeated_failures")
        self.assertEqual(status["consecutive_failures"], 5)
        self.assertEqual(self.events[0]["reason"], "repeated_failures")
        self.assertFalse(status["worker_active"])

    def test_only_lease_contention_preserves_prior_failure_count(self):
        with self.runtime.worker_run(self.sid) as worker:
            worker.failure_reason = "test_failure"
        with patch.object(self.runtime, "claim", side_effect=LeaseLost):
            self.assertEqual(self.run_ticks(), EXIT_UNHEALTHY)
        status = self.runtime.status(self.sid)
        self.assertEqual(status["consecutive_failures"], 1)
        self.assertFalse(status["worker_active"])
        self.assertEqual(self.run_ticks(), 0)
        self.assertEqual(self.runtime.status(self.sid)["consecutive_failures"], 0)

    def test_cli_migrates_existing_session_before_opening_clients(self):
        from psycopg import sql
        from psycopg.conninfo import make_conninfo

        schema = "old_" + uuid4().hex
        name = sql.Identifier(schema)
        with self.runtime._transaction() as db:
            db.execute(sql.SQL("CREATE SCHEMA {}").format(name))
        try:
            legacy_dsn = make_conninfo(DSN, options=f"-c search_path={schema}")
            legacy = PaperRuntime(legacy_dsn)
            legacy.initialize()
            legacy.create_session(self.sid, SessionConfig(
                "AAPL", D(1000), D(300), paper_account_id=self.venue.paper_account_id,
            ))
            with legacy._transaction() as db:
                db.execute("ALTER TABLE agents_session DROP COLUMN consecutive_failures, DROP COLUMN worker_active")

            def build(_path, account):
                self.assertEqual(account, self.venue.paper_account_id)
                status = legacy.status(self.sid)
                self.assertEqual(status["consecutive_failures"], 0)
                self.assertFalse(status["worker_active"])
                return self.venue, Source(), self.policy

            argv = ["paper_poll", "--confirm-paper-only", "--session", self.sid,
                    "--model-config", "fake.json", "--max-weight", "0.5"]
            output = io.StringIO()
            with (
                patch.object(sys, "argv", argv),
                patch.dict(os.environ, {"QBT_AGENTS_DSN": legacy_dsn}),
                patch("apps.agents.paper_poll._build_clients", side_effect=build),
                redirect_stdout(output),
            ):
                main()
            self.assertEqual(json.loads(output.getvalue())["reason"], "policy_hold")
        finally:
            with self.runtime._transaction() as db:
                db.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(name))

    def test_poll_abnormal_exit_counts_once_and_health_resets_counter(self):
        self.venue.clock_fault = True
        self.assertEqual(self.run_ticks(failure_limit=2), EXIT_UNHEALTHY)
        status = self.runtime.status(self.sid)
        self.assertEqual(status["consecutive_failures"], 1)
        self.assertFalse(status["worker_active"])
        self.venue.clock_fault = False

        def stop(_):
            raise SystemExit(0)

        with self.assertRaises(SystemExit) as exc:
            self.run_ticks(sleeper=stop)
        self.assertEqual(exc.exception.code, 0)
        status = self.runtime.status(self.sid)
        self.assertEqual(status["consecutive_failures"], 0)
        self.assertFalse(status["worker_active"])

    def test_poll_without_worker_ownership_never_calls_venue(self):
        with self.runtime.worker_run(self.sid):
            self.assertEqual(self.run_ticks(), EXIT_UNHEALTHY)
            self.assertEqual(self.events[0]["error_class"], "WorkerUnavailable")
            self.assertTrue(self.runtime.status(self.sid)["worker_active"])
        self.assertEqual(self.venue.calls, [])
        self.assertEqual(self.runtime.status(self.sid)["consecutive_failures"], 0)

    def test_distinguishes_guard_rejection_from_software_bug(self):
        for error, code, name in (
            (GuardError, EXIT_CONFIG, "PaperCycleError"),
            (TypeError, EXIT_SOFTWARE, "UnexpectedSoftwareError"),
        ):
            with self.subTest(error=error):
                self.events.clear()
                with patch("apps.agents.paper_poll.poll_once", side_effect=error("private body")):
                    self.assertEqual(self.run_ticks(), code)
                self.assertEqual(len(self.events), 1)
                self.assertEqual(self.events[0]["error_class"], name)
                self.assertTrue(self.events[0]["fatal"])
                self.assertNotIn("private body", repr(self.events))

    def test_unexpected_startup_software_bug_has_sanitized_exit(self):
        stderr = io.StringIO()
        argv = ["paper_poll", "--confirm-paper-only", "--session", self.sid,
                "--model-config", "fake.json", "--max-weight", "0.5"]
        with (
            patch.object(sys, "argv", argv),
            patch.dict(os.environ, {"QBT_AGENTS_DSN": DSN}),
            patch("apps.agents.paper_poll.PaperRuntime.active_status", side_effect=TypeError("private setup")),
            redirect_stderr(stderr),
            self.assertRaises(SystemExit) as exc,
        ):
            main()
        self.assertEqual(exc.exception.code, EXIT_SOFTWARE)
        self.assertEqual(stderr.getvalue(), "Unexpected paper setup software error.\n")

    def test_poller_runtime_bounds_connection_attempts(self):
        from psycopg.conninfo import conninfo_to_dict

        dsn = "postgresql://test:test-poll-password@localhost/paper"
        for suffix, expected in (("", "5"), ("?connect_timeout=3", "3")):
            with patch("apps.agents.paper_poll.PaperRuntime") as runtime:
                make_poll_runtime(dsn + suffix)
            configured = conninfo_to_dict(runtime.call_args.args[0])
            self.assertEqual(configured["connect_timeout"], expected)
            self.assertEqual(configured["password"], "test-poll-password")
        for suffix in ("?connect_timeout=0", "?connect_timeout=-1", "?connect_timeout=900"):
            with self.assertRaisesRegex(GuardError, "^invalid PostgreSQL polling connection configuration$"):
                make_poll_runtime(dsn + suffix)

    def test_fixture_bad_dsn_does_not_log_connection_details(self):
        with tempfile.TemporaryDirectory() as work:
            env = {**os.environ, "QBT_AGENTS_LOCAL_TEST_DSN": "malformed-private-dsn",
                   "QBT_AGENTS_STATE_DIR": work}
            result = subprocess.run([sys.executable, "-m", "apps.agents.deploy.poll_fixture", "supervise"],
                                    env=env, capture_output=True, text=True, timeout=5)
            self.assertEqual(result.returncode, EXIT_CONFIG)
            self.assertEqual(result.stderr, "Paper staging setup rejected; check private configuration.\n")
            self.assertFalse((Path(work) / "poll-heartbeat.json").exists())

    def test_supervised_http_fixtures_serve_fresh_health(self):
        with tempfile.TemporaryDirectory() as work:
            env = {**os.environ, "QBT_AGENTS_LOCAL_TEST_DSN": DSN, "QBT_AGENTS_STATE_DIR": work}
            fixture = [sys.executable, "-m", "apps.agents.deploy.poll_fixture"]
            marker = Path(work) / "poll-heartbeat.json"
            with subprocess.Popen([*fixture, "supervise"], env=env, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True) as proc:
                try:
                    deadline = time.monotonic() + 10
                    while not marker.is_file() and proc.poll() is None and time.monotonic() < deadline:
                        time.sleep(0.05)
                    self.assertTrue(marker.exists(), "staging poll did not publish a heartbeat")
                    self.assertEqual(subprocess.run([*fixture, "health"], env=env, timeout=5).returncode, 0)
                finally:
                    proc.terminate()
                    stdout, stderr = proc.communicate(timeout=10)
                self.assertEqual(proc.returncode, 0, stderr)
                events = [json.loads(line) for line in stdout.splitlines()]
                self.assertEqual(events[0]["event"], "tick_result")
                self.assertIn(events[0]["reason"], {"policy_hold", "already_decided"})
            self.assertFalse(marker.exists())
            self.assertEqual(subprocess.run([*fixture, "health"], env=env, timeout=5).returncode, 1)


class PollHeartbeatTests(TestCase):
    def test_restart_brake_reports_unhealthy_but_operator_pause_does_not(self):
        with tempfile.TemporaryDirectory() as work:
            marker = Path(work) / "heartbeat.json"
            update_heartbeat(marker, {"event": "tick_result", "reason": "paused"})
            self.assertTrue(healthy(marker))
            update_heartbeat(marker, {"event": "tick_result", "reason": "repeated_failures"})
            self.assertTrue(marker.exists())
            self.assertTrue(json.loads(marker.read_text())["paused"])
            self.assertFalse(healthy(marker))

    def test_any_tick_result_renews_heartbeat_without_private_payload(self):
        with tempfile.TemporaryDirectory() as work:
            marker = Path(work) / "heartbeat.json"
            for reason in (
                "policy_hold", "market_closed", "provider_failure", "other_reason", "paused", "venue_mismatch",
            ):
                update_heartbeat(marker, {
                    "event": "tick_result",
                    "reason": reason,
                    "client_order_id": "private value that must not reach heartbeat",
                })
                doc = json.loads(marker.read_text())
                self.assertEqual(set(doc), {"beat_epoch", "mode", "paused", "restart_braked",
                                            "model_health_available", "model_stop_reason", "model_sample_epoch"})
                self.assertFalse(doc["model_health_available"])
                self.assertIsNone(doc["model_stop_reason"])
                self.assertEqual(doc["paused"], reason in {"paused", "venue_mismatch"})
            update_heartbeat(marker, {"event": "tick_error", "error_class": "VenueUnavailable"})
            self.assertFalse(marker.exists())
