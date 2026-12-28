"""Replay curated PaperOrder conformance cases against PostgreSQL."""

import json
import os
import tempfile
import unittest
from contextlib import contextmanager
from dataclasses import replace
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from apps.agents.runtime import GuardError, LeaseLost, Observation, PaperRuntime, SessionConfig
from apps.agents.venue_contract import VenueOrder, VenuePreflightFailed, VenueUnavailable

D = Decimal
DSN = os.getenv("QBT_AGENTS_TEST_DSN")
CORPUS = Path(__file__).with_name("fixtures") / "paper_protocol_traces_v1.json"
FIELDS = ("phase", "reserved", "paused", "submits", "fill_delta", "journal")
MODEL_DIR = Path(__file__).resolve().parents[3] / "verification" / "paper-order"
MODEL_FILES = ("PaperOrder.tla", "PaperOrder.cfg")


def load_corpus(path=CORPUS, model_dir=MODEL_DIR):
    corpus = json.loads(path.read_text(encoding="utf-8"))
    if corpus["version"] != 1 or corpus["model"] != "PaperOrder":
        raise ValueError("unsupported paper protocol trace corpus")
    expected = corpus["model_sha256"]
    if set(expected) != set(MODEL_FILES):
        raise ValueError("trace corpus must pin both model and configuration")
    for name in MODEL_FILES:
        # Git may expand LF to CRLF on checkout; preserve all other bytes.
        actual = sha256((model_dir / name).read_bytes().replace(b"\r\n", b"\n")).hexdigest()
        if actual != expected[name]:
            raise ValueError(f"{name} no longer matches the curated cases; review them before refreshing the hash")
    traces = corpus["traces"]
    if not isinstance(traces, list) or not traces:
        raise ValueError("trace corpus must contain at least one case")
    cases = {}
    for trace in traces:
        name, steps = trace["name"], trace["steps"]
        if not isinstance(name, str) or not name.strip():
            raise ValueError("trace case must have a nonempty name")
        if name in cases:
            raise ValueError(f"duplicate trace case {name!r}")
        if not isinstance(steps, list) or not steps:
            raise ValueError(f"trace case {name!r} must contain at least one step")
        cases[name] = steps
    return cases


class SimulatedCrash(Exception):
    """Abort one invocation and let its current transaction roll back."""


class InMemoryVenue:
    """One local order and optionally hidden lookup results; never uses a network."""

    def __init__(self):
        self.submissions = []
        self.report = None
        self.crash_on_accept = False
        self.timeout_before_accept = False
        self.pending = None
        self.missed = False
        self.lookup_missing = False

    def submit(self, order):
        self.submissions.append(order.client_order_id)
        report = VenueOrder(order.client_order_id, order.symbol, "open", D(0))
        if self.timeout_before_accept:
            self.pending = report
            raise VenueUnavailable("timeout before remote acceptance became visible")
        self.report = report
        if self.crash_on_accept:
            raise SimulatedCrash("venue accepted without a durable acknowledgement")
        return self.report

    def lookup(self, client_order_id, symbol):
        if self.lookup_missing or self.report is None:
            self.missed = True
            return None
        assert (client_order_id, symbol) == (self.report.client_order_id, self.report.symbol)
        return self.report


class Replay:
    def __init__(self, runtime, case):
        self.runtime = runtime
        self.case = case
        self.sid = uuid4().hex
        self.venue = InMemoryVenue()
        self.runtime.create_session(self.sid, SessionConfig("BTC/USD", D(100), D(100)))
        self.last_position = D(0)
        self.journal_cursor = len(self.runtime.journal(self.sid))
        self.lease = self.stale = self.client_id = None
        self.history = []

    def observe(self, action, expected):
        status = self.runtime.status(self.sid)
        with self.runtime._transaction() as db:
            buy, sell = self.runtime._reservations(db, self.sid)
        orders = status["orders"]
        assert len(orders) <= 1, f"{self.case}: multiple orders: {orders!r}"
        order = orders[0] if orders else None
        phase = {"filled": "terminal"}.get(order["state"], order["state"]) if order else "empty"
        position = status["position"]
        delta = position - self.last_position
        self.last_position = position
        journal = self.runtime.journal(self.sid)
        events = [entry["kind"] for entry in journal[self.journal_cursor:]]
        self.journal_cursor = len(journal)
        assert sell == 0 and buy >= 0, f"{self.case}: unexpected reservation {buy=}, {sell=}"
        assert (order["filled"] if order else 0) == position, f"{self.case}: order/ledger fill mismatch"
        assert not self.venue.submissions or set(self.venue.submissions) == {self.client_id}
        actual = dict(zip(FIELDS, (phase, bool(buy), status["paused"], len(self.venue.submissions), delta, events),
                          strict=True))
        wanted = dict(zip(FIELDS, expected, strict=True))
        self.history.append(f"{action}: {actual!r}")
        if actual != wanted:
            trace = "\n".join(f"  {n:02d}. {line}" for n, line in enumerate(self.history, start=1))
            raise AssertionError(f"{self.case} / {action}\nexpected {wanted!r}\nactual   {actual!r}\ntrace:\n{trace}")

    @contextmanager
    def after_marker(self, callback):
        original = self.runtime._transaction
        commits = 0

        @contextmanager
        def interleave():
            nonlocal commits
            with original() as db:
                yield db
            commits += 1
            if commits == 2:
                # The first commit prepares; the second authorizes send.
                callback()

        with patch.object(self.runtime, "_transaction", interleave):
            yield

    def run(self, steps):
        for index, step in enumerate(steps, start=1):
            action = "<invalid>"
            try:
                action = step["action"]
                self.apply(action, step)
                self.observe(action, step["expect"])
            except (AssertionError, GuardError, KeyError, TypeError, ValueError) as error:
                raise AssertionError(f"{self.case} step {index} ({action}): {error}") from error

    def apply(self, action, step):
        rt = self.runtime
        if action == "claim":
            self.lease = rt.claim(self.sid, "worker-a", ttl_seconds=300)
        elif action == "queue":
            # Use server time for a fresh observation, without waiting on clock expiry.
            observation = Observation("one", rt.status(self.sid)["db_now"], {"close": "20"})
            self.client_id = rt.queue(self.lease, observation, "buy", D(2), D(20))
        elif action == "mark_pause_cancel_unsent":
            def pause_after_marker():
                rt.set_paused(self.sid, True)
                self.observe("Mark → Pause", step["marked"])

            with self.after_marker(pause_after_marker):
                assert rt.dispatch_one(self.lease, self.venue) is None
        elif action == "cancel_with_local_presend_proof":
            # Implementation-only adapter boundary, not a TLC-derived transition.
            with patch.object(self.venue, "submit", side_effect=VenuePreflightFailed("clock")) as preflight:
                assert rt.dispatch_one(self.lease, self.venue) is None
            preflight.assert_called_once()
            assert not self.venue.submissions
            event = rt.journal(self.sid)[-1]
            assert event["payload"]["reason"] == "venue_preflight_clock"
        elif action == "crash_after_mark":
            def crash():
                raise SimulatedCrash("crash after durable marker, before venue boundary")

            with self.after_marker(crash), self.expect_exception(SimulatedCrash):
                rt.dispatch_one(self.lease, self.venue)
        elif action == "crash_after_accept":
            self.venue.crash_on_accept = True
            try:
                with self.expect_exception(SimulatedCrash):
                    rt.dispatch_one(self.lease, self.venue)
            finally:
                self.venue.crash_on_accept = False
        elif action == "timeout_before_accept":
            self.venue.timeout_before_accept = True
            try:
                assert rt.dispatch_one(self.lease, self.venue) == self.client_id
            finally:
                self.venue.timeout_before_accept = False
            assert rt.status(self.sid)["pause_reason"] == "dispatch_uncertain"
        elif action == "accept_late":
            if self.venue.pending is None or not self.venue.missed or self.venue.report is not None:
                raise AssertionError("late acceptance needs a timed-out submission and a missing lookup")
            self.venue.report, self.venue.pending = self.venue.pending, None
        elif action == "takeover":
            self.stale = self.lease
            # Fault injection: expire ownership only, never touch order or ledger state.
            with rt._transaction() as db:
                db.execute("UPDATE agents_session SET lease_until=clock_timestamp() WHERE session_id=%s", (self.sid,))
            self.lease = rt.claim(self.sid, "worker-b", ttl_seconds=300)
            assert self.lease.epoch == self.stale.epoch + 1
        elif action == "stale_dispatch":
            with self.expect_exception(LeaseLost):
                rt.dispatch_one(self.stale, self.venue)
        elif action == "dispatch_blocked":
            assert rt.dispatch_one(self.lease, self.venue) is None
        elif action == "lookup_missing":
            self.venue.lookup_missing = True
            try:
                assert rt.reconcile(self.lease, self.venue) == 0
            finally:
                self.venue.lookup_missing = False
        elif action == "report":
            if self.venue.report is None:
                raise AssertionError("report requires prior venue acceptance")
            q = D(step["quantity"])
            self.venue.report = replace(self.venue.report, status=step["status"], filled_quantity=q,
                                        average_fill_price=D(20) if q else None)
            rt.reconcile(self.lease, self.venue)
        elif action == "resume_refused":
            with self.expect_exception(GuardError):
                rt.set_paused(self.sid, False)
        elif action == "resume":
            rt.set_paused(self.sid, False)
        else:
            raise AssertionError(f"unknown trace action {action!r}")

    @staticmethod
    @contextmanager
    def expect_exception(expected):
        try:
            yield
        except expected:
            return
        raise AssertionError(f"missing expected {expected.__name__}")


class PaperProtocolCorpusTests(unittest.TestCase):
    def test_curated_cases_are_pinned_to_the_model_and_configuration(self):
        self.assertTrue(load_corpus())

    def test_hash_accepts_crlf_checkout_but_rejects_changed_model_content(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            for name in MODEL_FILES:
                raw = (MODEL_DIR / name).read_bytes().replace(b"\r\n", b"\n")
                (directory / name).write_bytes(raw.replace(b"\n", b"\r\n"))
            self.assertEqual(load_corpus(model_dir=directory), load_corpus())
            model = directory / MODEL_FILES[0]
            model.write_bytes(model.read_bytes() + b" ")
            with self.assertRaisesRegex(ValueError, "no longer matches"):
                load_corpus(model_dir=directory)

    def test_trace_names_are_unique_and_cases_are_nonempty(self):
        original = json.loads(CORPUS.read_text(encoding="utf-8"))
        first = original["traces"][0]
        bad = [
            ([], "at least one case"),
            ([{**first, "steps": []}], "at least one step"),
            ([first, first], "duplicate trace case"),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "trace.json"
            for traces, diagnostic in bad:
                with self.subTest(diagnostic=diagnostic):
                    path.write_text(json.dumps({**original, "traces": traces}), encoding="utf-8")
                    with self.assertRaisesRegex(ValueError, diagnostic):
                        load_corpus(path=path)


@unittest.skipUnless(DSN, "set QBT_AGENTS_TEST_DSN to an isolated disposable PostgreSQL database")
class PaperProtocolConformanceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.runtime = PaperRuntime(DSN)
        cls.runtime.initialize()
        cls.traces = load_corpus()

    def test_curated_model_traces(self):
        for name, steps in self.traces.items():
            with self.subTest(trace=name):
                Replay(self.runtime, name).run(steps)

    def test_implementation_presend_trace_releases_only_after_known_unsent(self):
        Replay(self.runtime, "implementation-preflight-proof").run([
            {"action": "claim", "expect": ["empty", False, False, 0, 0, []]},
            {"action": "queue", "expect": ["queued", True, False, 0, 0, ["queued"]]},
            {"action": "cancel_with_local_presend_proof",
             "expect": ["canceled", False, False, 0, 0, ["dispatch_prepared", "dispatch_marked", "unsent_canceled"]]},
            {"action": "dispatch_blocked", "expect": ["canceled", False, False, 0, 0, []]},
        ])

    def test_report_before_acceptance_has_a_trace_diagnostic(self):
        with self.assertRaisesRegex(AssertionError, r"bad-report step 1 \(report\): report requires prior"):
            Replay(self.runtime, "bad-report").run([{"action": "report", "quantity": 0}])

    def test_unsafe_retry_expectation_is_rejected_with_trace(self):
        steps = self.traces["accepted-before-lost-ack-duplicate-and-older-reports"][:6]
        # The weakened TLC control expects a second Submit after MissingLookup.
        # Demand this unsafe observable count from the real implementation.
        wrong = steps[-1]["expect"].copy()
        wrong[FIELDS.index("submits")] = 2
        steps[-1] = {**steps[-1], "expect": wrong}
        with self.assertRaises(AssertionError) as error:
            Replay(self.runtime, "unsafe-retry-control").run(steps)
        diagnostic = str(error.exception)
        for part in ("step 6 (dispatch_blocked)", "'submits': 2", "'submits': 1", "trace:", "lookup_missing"):
            self.assertIn(part, diagnostic)
