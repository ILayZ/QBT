"""Cost accounting uses only synthetic complete/aborted collector journals."""

import hashlib
import io
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import zipfile
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

from apps.agents import lab_collector as collector
from apps.agents import lab_cost
from apps.agents import lab_forward as forward
from apps.agents.model_gateway import HttpResponse
from apps.agents.paper import InvalidInput, hash_bytes, json_bytes
from apps.agents.tests.test_lab_collector import CONFIG, KEY, PROMPT, packet, response
from apps.agents.tests.test_lab_forward import START, STEP, N, plan, receipt


class CostReportTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / "capture.sqlite3"

    def initialize(self, config=CONFIG, frozen=None):
        forward.register(
            self.path, {**(frozen or plan()), "model_id": config.model, "prompt_sha256": hash_bytes(PROMPT)},
            clock=lambda: START - STEP,
        )
        collector.configure(self.path, config, PROMPT, clock=lambda: START - STEP)

    def capture(self, slot, action="buy", transport=None):
        return collector.collect(
            self.path, packet(slot), PROMPT, KEY, clock=receipt(slot),
            transport=transport or (lambda *args: response(action=action)),
        )

    def complete(self, action="buy"):
        for slot in range(N):
            self.capture(slot, action)

    def test_complete_replay_is_read_only_and_exposes_only_estimate(self):
        self.initialize()
        self.complete()
        before = self.path.read_bytes()
        result = lab_cost.report(self.path, quote_currency="USD")
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(result["registered_slots"], N)
        self.assertEqual(result["attempts"], N)
        self.assertEqual(result["accepted_proposals"], N)
        self.assertEqual(result["known_estimated_spend_nano_usd"], N * 10800)
        self.assertEqual(result["total_estimated_spend_usd"], "0.0001296")
        self.assertIsNone(result["total_billed_spend_usd"])
        self.assertEqual(result["estimated_cost_per_accepted_proposal_usd"], "0.0000108")
        self.assertIs(result["actual_billing_reconciled"], False)
        self.assertIs(result["promotion_authorized"], False)
        self.assertEqual(result["net_value"]["status"], "estimated")
        baseline = result["net_value"]["baselines"]["dca"]
        self.assertEqual(
            Decimal(baseline["estimated_incremental_net_value_usd"]),
            Decimal(baseline["incremental_pnl_quote_before_ai_cost"]) - Decimal("0.0001296"),
        )
        with zipfile.ZipFile(io.BytesIO(forward.export(self.path))) as archive:
            spec_bytes = archive.read("comparison-spec.json")
            bars_bytes = archive.read("bars.csv")
        spec_path = self.root / "spec.json"
        bars_path = self.root / "bars.csv"
        spec_path.write_bytes(spec_bytes)
        bars_path.write_bytes(bars_bytes)
        replay = subprocess.check_output(
            [sys.executable, "-m", "apps.agents.lab", "run", "--spec", str(spec_path), "--bars", str(bars_path)],
            timeout=10,
        )
        self.assertEqual(result["net_value"]["comparison_sha256"], hash_bytes(replay))
        self.assertEqual(result["net_value"]["comparison_spec_sha256"], hash_bytes(spec_bytes))
        self.assertEqual(result["net_value"]["dataset_sha256"], hash_bytes(bars_bytes))
        self.assertEqual(len(result["attempt_evidence"]), N)
        self.assertNotIn(KEY, json.dumps(result))
        self.assertNotIn(PROMPT.decode(), json.dumps(result))
        command = [sys.executable, "-m", "apps.agents.lab_cost", "--journal", str(self.path),
                   "--quote-currency", "USD"]
        receipt_bytes = subprocess.check_output(command, timeout=10)
        self.assertEqual(json.loads(receipt_bytes), result)
        self.assertEqual(hashlib.sha256(self.path.read_bytes()).digest(), hashlib.sha256(before).digest())

    def test_free_cost_and_non_usd_incomparable(self):
        self.initialize()
        for slot in range(N):
            self.capture(slot, transport=lambda *args: response(
                action="buy", usage={"prompt_tokens": 0, "completion_tokens": 0},
            ))
        result = lab_cost.report(self.path, quote_currency="EUR")
        self.assertEqual(result["total_estimated_spend_usd"], "0")
        self.assertEqual(result["unknown_spend_attempts"], 0)
        self.assertIsNone(result["total_billed_spend_usd"])
        self.assertEqual(result["net_value"]["status"], "incomparable_currency")
        for baseline in result["net_value"]["baselines"].values():
            self.assertIsNone(baseline["estimated_incremental_net_value_usd"])

    def test_failed_attempt_does_not_disappear_or_become_free(self):
        self.initialize()
        self.capture(0)
        failure = self.capture(1, transport=lambda *args: HttpResponse(500, b""))
        self.assertEqual(failure["state"], "failed")
        result = lab_cost.report(self.path, quote_currency="USD")
        self.assertEqual(result["known_estimated_spend_nano_usd"], 10800)
        self.assertEqual(result["failed_attempts"], 1)
        self.assertEqual(result["unknown_spend_attempts"], 1)
        self.assertEqual(result["unknown_attempt_reservations_nano_usd"], CONFIG.reservation)
        self.assertEqual(result["net_value"]["status"], "incomplete_or_unknown_spend")
        self.assertIsNone(result["total_estimated_spend_usd"])
        self.assertIsNone(result["estimated_cost_per_attempt_usd"])

    def test_model_mismatch_counters_are_not_treated_as_known_price(self):
        self.initialize()
        failed = self.capture(0, transport=lambda *args: response(model="other-2030-01-01"))
        self.assertIsNotNone(failed["estimated_cost_nano_usd"])
        result = lab_cost.report(self.path, quote_currency="USD")
        self.assertEqual(result["priced_estimated_attempts"], 0)
        self.assertEqual(result["unknown_spend_attempts"], 1)
        self.assertIsNone(result["total_estimated_spend_usd"])

    def test_reservation_left_by_interruption_remains_unknown(self):
        self.initialize()
        self.capture(0, transport=lambda *args: HttpResponse(503, b""))
        row = collector.audit(self.path)["attempts"][0]
        with sqlite3.connect(self.path) as db:
            reservation = {k: row[k] for k in lab_cost.COMMON}
            reservation["state"] = "reserved"
            db.execute("UPDATE collector_attempt SET receipt=? WHERE slot=0", (json_bytes(reservation),))
        result = lab_cost.report(self.path, quote_currency="USD")
        self.assertEqual(result["unsettled_attempts"], 1)
        self.assertEqual(result["unknown_spend_attempts"], 1)
        self.assertIsNone(result["total_estimated_spend_usd"])

    def test_capture_link_and_pricing_tampering_rejected(self):
        self.initialize()
        self.capture(0)
        row = collector.audit(self.path)["attempts"][0]
        for field, altered in [
            ("estimated_cost_nano_usd", 0), ("record_sha256", "0" * 64), ("reserved_nano_usd", 1),
        ]:
            with self.subTest(field=field):
                with sqlite3.connect(self.path) as db:
                    db.execute("UPDATE collector_attempt SET receipt=? WHERE slot=0",
                               (json_bytes({**row, field: altered}),))
                with self.assertRaises(InvalidInput):
                    lab_cost.report(self.path, quote_currency="USD")

    def test_missing_receipt_and_missing_file_never_create_ledger(self):
        self.initialize()
        self.capture(0)
        with sqlite3.connect(self.path) as db:
            db.execute("DELETE FROM collector_attempt")
        with self.assertRaises(InvalidInput):
            lab_cost.report(self.path, quote_currency="USD")
        missing = self.root / "missing.sqlite3"
        with self.assertRaises(sqlite3.Error):
            lab_cost.report(missing, quote_currency="USD")
        self.assertFalse(missing.exists())

    def test_duplicate_request_digests_are_rejected(self):
        self.initialize()
        first, second = self.capture(0), self.capture(1)
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE collector_attempt SET receipt=? WHERE slot=1", (
                json_bytes({**second, "request_sha256": first["request_sha256"]}),
            ))
        with self.assertRaisesRegex(InvalidInput, "duplicate collector request digest"):
            lab_cost.report(self.path, quote_currency="USD")

    def test_zero_baseline_pnl_is_not_divided_into(self):
        frozen = plan()
        frozen["gate"]["lab_spec"].update(fee_fraction="0", slippage_fraction="0")
        self.initialize(frozen=frozen)
        for slot in range(N):
            observed = {**packet(slot), "open": "100", "close": "100"}
            collector.collect(
                self.path, observed, PROMPT, KEY, clock=receipt(slot),
                transport=lambda *args: response(action="buy"),
            )
        result = lab_cost.report(self.path, quote_currency="USD")
        baseline = result["net_value"]["baselines"]["dca"]
        self.assertEqual(baseline["baseline_pnl_quote"], "0")
        self.assertEqual(baseline["estimated_incremental_net_value_usd"], "-0.0001296")

    def test_positive_increment_can_be_negative_after_cost(self):
        # Rising open prices favor immediate DCA; use an alternating buy/defer
        # fixture with explicit price path chosen to favor delayed buying.
        self.initialize(replace(CONFIG, input_nano_usd_per_token=30_000_000,
                                output_nano_usd_per_token=30_000_000, max_reserved_nano_usd=10**14))
        for slot in range(N):
            observed = {**packet(slot), "open": str(110 - slot), "close": str(110 - slot)}
            collector.collect(
                self.path, observed, PROMPT, KEY, clock=receipt(slot),
                transport=lambda *args: response(action="defer"),
            )
        result = lab_cost.report(self.path, quote_currency="USD")
        baseline = result["net_value"]["baselines"]["dca"]
        self.assertLess(Decimal(baseline["baseline_pnl_quote"]), 0)
        self.assertGreater(Decimal(baseline["incremental_pnl_quote_before_ai_cost"]), 0)
        self.assertLess(Decimal(baseline["estimated_incremental_net_value_usd"]), 0)


if __name__ == "__main__":
    unittest.main()
