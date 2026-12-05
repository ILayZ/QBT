"""Forward experiment temporal, durable capture, and offline export coverage."""

import copy
import io
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from apps.agents.lab import compare
from apps.agents.lab_forward import export, record, register, status
from apps.agents.lab_gate import evaluate
from apps.agents.lab_report import render_report
from apps.agents.paper import InvalidInput, hash_bytes, read_bars

START = datetime(2030, 1, 1, tzinfo=timezone.utc)
STEP = timedelta(minutes=5)
N = 12


def stamp(value):
    return value.isoformat().replace("+00:00", "Z")


def plan():
    return {
        "version": 1, "feed_id": "fixture:ohlc", "model_id": "fixture:buy-v1", "prompt_sha256": "a" * 64,
        "engine_git_sha": "b" * 40, "start": stamp(START), "end": stamp(START + STEP * N), "bar_seconds": 300,
        "gate": {
            "version": 1,
            "lab_spec": {
                "version": 1, "symbol": "TEST", "initial_cash": "1000", "contribution": "100",
                "every_bars": 2, "max_deferral_bars": 1, "fee_fraction": "0.001",
                "slippage_fraction": "0.0005", "rule_dip_fraction": "0.025",
            },
            "train": [0, 4], "holdouts": [[4, 8], [8, 12]],
            "thresholds": {
                "min_bars": 4, "min_return_advantage": "0.005",
                "min_drawdown_reduction": "0.005", "max_return_shortfall": "0.005",
            },
        },
    }


def proposal(slot, **updates):
    return {
        "feed_id": "fixture:ohlc", "model_id": "fixture:buy-v1", "prompt_sha256": "a" * 64,
        "bar_open": stamp(START + slot * STEP), "open": str(99 + slot), "close": str(100 + slot),
        "proposal": "buy", "cost_usd": "0.001", **updates,
    }


def receipt(slot):
    return lambda: START + (slot + 1) * STEP + timedelta(milliseconds=12)


class ForwardLabTests(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(root)
        self.path = self.root / "capture.sqlite3"

    def initialize(self):
        return register(self.path, plan(), clock=lambda: START - STEP)

    def complete(self):
        self.initialize()
        for slot in range(N):
            # Each record opens a new connection, as it would after a process restart.
            record(self.path, proposal(slot), clock=receipt(slot))

    def test_registration_must_precede_start_and_cannot_be_replaced(self):
        with self.assertRaisesRegex(InvalidInput, "before the first bar"):
            register(self.path, plan(), clock=lambda: START)
        self.assertFalse(self.path.exists())
        original = self.initialize()
        with self.assertRaises(FileExistsError):
            self.initialize()
        self.assertEqual(status(self.path)["registration_sha256"], original["registration_sha256"])

    def test_rejects_bad_plan_before_creating_journal(self):
        source = plan()
        bad = [
            {**source, "end": stamp(START + 11 * STEP + timedelta(seconds=1))},
            {**source, "prompt_sha256": "unversioned"},
            {**source, "gate": {**source["gate"], "holdouts": [[3, 7], [8, 12]]}},
        ]
        for item in bad:
            with self.subTest(item=item), self.assertRaises(InvalidInput):
                register(self.path, item, clock=lambda: START - STEP)
            self.assertFalse(self.path.exists())

    def test_no_early_late_mismatched_skipped_or_duplicate_capture(self):
        original = self.initialize()
        checks = (
            (proposal(0), lambda: START + STEP - timedelta(microseconds=1), "after bar close"),
            (proposal(0), lambda: START + 2 * STEP, "before the next bar closes"),
            (proposal(1), receipt(1), "out of order"),
            (proposal(0, model_id="other"), receipt(0), "differs from registration"),
        )
        for packet, clock, reason in checks:
            with self.subTest(reason=reason), self.assertRaisesRegex(InvalidInput, reason):
                record(self.path, packet, clock=clock)
        self.assertEqual(status(self.path)["captured"], 0)
        first = record(self.path, proposal(0), clock=lambda: START + STEP)
        self.assertEqual(first["previous_sha256"], original["registration_sha256"])
        with self.assertRaisesRegex(InvalidInput, "duplicate"):
            record(self.path, proposal(0), clock=receipt(0))
        with self.assertRaisesRegex(InvalidInput, "incomplete"):
            export(self.path)

    def test_export_is_deterministic_delayed_and_replays_to_html(self):
        self.complete()
        self.assertIsNone(status(self.path)["next_bar_open_close_deadline"])
        archive = export(self.path)
        self.assertEqual(export(self.path), archive)
        with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
            bars_bytes = bundle.read("bars.csv")
            lab_bytes = bundle.read("comparison-spec.json")
            gate_bytes = bundle.read("shadow-spec.json")
            evidence = json.loads(bundle.read("evidence.json"))
        self.assertEqual(evidence["reported_total_cost_usd"], "0.012")
        self.assertEqual(evidence["bars_sha256"], hash_bytes(bars_bytes))
        self.assertEqual(evidence["comparison_spec_sha256"], hash_bytes(lab_bytes))
        self.assertEqual(evidence["gate_spec_sha256"], hash_bytes(gate_bytes))
        self.assertEqual(len(evidence["rows"]), N)
        self.assertEqual(evidence["rows"][-1]["record_sha256"], evidence["journal_head_sha256"])
        self.assertEqual(evidence["reset_bars"], [0, 4, 8])
        lab = json.loads(lab_bytes)
        self.assertEqual(lab["agent_actions"], ["defer", "buy", "buy", "buy"] * 3)
        csv = self.root / "bars.csv"
        csv.write_bytes(bars_bytes)
        bars, digest = read_bars(csv)
        comparison = compare(bars, digest, lab)
        gate = evaluate(bars, digest, json.loads(gate_bytes))
        initial_agent_fill = next(e for e in comparison["participants"]["agent"]["events"] if e["event"] == "fill")
        stamp_of_fill = initial_agent_fill["timestamp"]
        self.assertEqual(stamp_of_fill, stamp(START + 2 * STEP))
        self.assertIn("Shadow gate", render_report(comparison, gate))
        cli = subprocess.check_output(
            [sys.executable, "-m", "apps.agents.lab_forward", "export", "--journal", self.path],
        )
        self.assertEqual(cli, archive)

    def test_export_rejects_modified_or_rechained_partial_history(self):
        self.complete()
        with sqlite3.connect(self.path) as conn:
            payload = conn.execute("SELECT payload FROM capture WHERE slot=2").fetchone()[0]
            modified = payload.replace(b'"proposal":"buy"', b'"proposal":"defer"')
            self.assertNotEqual(payload, modified)
            conn.execute("UPDATE capture SET payload=?, sha=? WHERE slot=2", (modified, hash_bytes(modified)))
        with self.assertRaisesRegex(InvalidInput, "previous record"):
            export(self.path)

    def test_pins_plan_even_if_caller_mutates_original_object(self):
        source = plan()
        original = copy.deepcopy(source)
        register(self.path, source, clock=lambda: START - STEP)
        source["model_id"] = "modified"
        captured = record(self.path, proposal(0), clock=receipt(0))
        self.assertEqual(captured["observation"]["feed_id"], original["feed_id"])
        self.assertEqual(status(self.path)["captured"], 1)
