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
from apps.agents.lab_forward import SlotExpired, export, record, register, status
from apps.agents.lab_gate import evaluate
from apps.agents.lab_report import render_report
from apps.agents.paper import InvalidInput, hash_bytes, json_bytes, read_bars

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

    def test_evidence_plan_is_sealed_and_exported_without_overrides(self):
        count = 168
        source = plan()
        source["end"] = stamp(START + STEP * count)
        gate = source["gate"]
        evidence = {"seed": 42, "min_holdouts": 2, "min_total_holdout_bars": 128}
        gate.update(version=2, evidence=evidence, train=[0, 40], holdouts=[[40, 104], [104, 168]])
        register(self.path, source, clock=lambda: START - STEP)
        original = status(self.path, clock=lambda: START - STEP)["registration_sha256"]
        for field in ("seed", "min_holdouts", "min_total_holdout_bars"):
            with self.subTest(field=field):
                # Use a common valid baseline for each pair so only evidence changes.
                larger = copy.deepcopy(source)
                larger["end"] = stamp(START + STEP * 232)
                larger["gate"]["holdouts"].append([168, 232])
                base_path = self.root / f"{field}-base.sqlite3"
                changed_path = self.root / f"{field}-changed.sqlite3"
                register(base_path, larger, clock=lambda: START - STEP)
                larger["gate"]["evidence"][field] += 1
                register(changed_path, larger, clock=lambda: START - STEP)
                self.assertNotEqual(status(base_path)["registration_sha256"],
                                    status(changed_path)["registration_sha256"])
        for slot in range(count):
            record(self.path, proposal(slot), clock=receipt(slot))
        with zipfile.ZipFile(io.BytesIO(export(self.path))) as archive:
            spec = json.loads(archive.read("shadow-spec.json"))
            self.assertEqual(spec["evidence"], evidence)
            seal = json.loads(archive.read("evidence.json"))
            self.assertEqual(seal["plan"]["gate"], gate)
            self.assertEqual(seal["registration_sha256"], original)
            path = self.root / "bars.csv"
            path.write_bytes(archive.read("bars.csv"))
        bars, sha = read_bars(path)
        artifact = evaluate(bars, sha, spec)
        self.assertEqual((artifact["schema_version"], artifact["bootstrap"]["seed"]), (4, 42))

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
            (proposal(1), lambda: START + STEP, "out of order"),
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
        done = status(self.path, clock=lambda: START + (N + 2) * STEP)
        self.assertIsNone(done["next_bar_open_close_deadline"])
        self.assertFalse(done["expired"])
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

    def test_export_rejects_middle_edit_with_broken_chain(self):
        self.complete()
        with sqlite3.connect(self.path) as conn:
            payload = conn.execute("SELECT payload FROM capture WHERE slot=2").fetchone()[0]
            modified = payload.replace(b'"proposal":"buy"', b'"proposal":"defer"')
            self.assertNotEqual(payload, modified)
            conn.execute("UPDATE capture SET payload=?, sha=? WHERE slot=2", (modified, hash_bytes(modified)))
        with self.assertRaisesRegex(InvalidInput, "previous record"):
            export(self.path)

    def test_offset_clocks_are_normalized_at_registration_and_receipt(self):
        other = timezone(timedelta(hours=5, minutes=30))
        seal = register(self.path, plan(), clock=lambda: (START - STEP).astimezone(other))
        self.assertEqual(seal["registered_at"], stamp(START - STEP))
        row = record(self.path, proposal(0), clock=lambda: receipt(0)().astimezone(other))
        self.assertEqual(row["received_at"], stamp(receipt(0)()))
        self.assertEqual(status(self.path, clock=lambda: receipt(0)().astimezone(other))["captured"], 1)

    def test_naive_clocks_do_not_create_or_modify_journal(self):
        def naive():
            return (START - STEP).replace(tzinfo=None)

        with self.assertRaisesRegex(InvalidInput, "timezone-aware"):
            register(self.path, plan(), clock=naive)
        self.assertFalse(self.path.exists())
        self.initialize()
        with self.assertRaisesRegex(InvalidInput, "timezone-aware"):
            record(self.path, proposal(0), clock=naive)
        with self.assertRaisesRegex(InvalidInput, "timezone-aware"):
            status(self.path, clock=naive)
        self.assertEqual(status(self.path)["captured"], 0)

    def test_registration_cannot_be_published_after_start(self):
        ticks = iter((START - STEP, START))
        with self.assertRaisesRegex(InvalidInput, "before registration could be published"):
            register(self.path, plan(), clock=lambda: next(ticks))
        self.assertFalse(self.path.exists())

    def test_process_crash_leaves_either_no_journal_or_a_complete_registration(self):
        source = self.root / "plan.json"
        source.write_bytes(json_bytes(plan()))
        script = """
import json
import os
import sys
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from apps.agents import lab_forward as f

mode, path, source, now = sys.argv[1:]
original_connect = f._connect
original_link = os.link

class CrashOnCommit:
    def __init__(self, conn):
        self.conn = conn

    def __getattr__(self, name):
        return getattr(self.conn, name)

    def commit(self):
        os._exit(79)

@contextmanager
def connect(path):
    with original_connect(path) as conn:
        yield CrashOnCommit(conn)

def link(src, dst):
    if mode == "after_publish":
        original_link(src, dst)
    os._exit(79)

patcher = patch.object(f, "_connect", connect) if mode == "before_commit" else patch.object(f.os, "link", link)
with patcher:
    f.register(Path(path), json.loads(Path(source).read_bytes()), clock=lambda: datetime.fromisoformat(now))
"""
        for mode in ("before_commit", "before_publish", "after_publish"):
            with self.subTest(mode=mode):
                path = self.root / f"{mode}.sqlite3"
                child = subprocess.run(
                    [sys.executable, "-c", script, mode, str(path), str(source), stamp(START - STEP)],
                    capture_output=True,
                )
                self.assertEqual(child.returncode, 79, child.stderr)
                if mode != "after_publish":
                    self.assertFalse(path.exists())
                    register(path, plan(), clock=lambda: START - STEP)
                else:
                    with self.assertRaises(FileExistsError):
                        register(path, plan(), clock=lambda: START - STEP)
                self.assertEqual(status(path)["captured"], 0)

    def test_expired_slot_is_visible_and_takes_priority_over_out_of_order(self):
        self.initialize()
        deadline = START + 2 * STEP
        self.assertFalse(status(self.path, clock=lambda: deadline - timedelta(microseconds=1))["expired"])
        expired = status(self.path, clock=lambda: deadline)
        self.assertTrue(expired["expired"])
        self.assertEqual(expired["expired_slot"], 0)
        self.assertEqual(expired["expired_at"], stamp(deadline))
        self.assertIsNone(expired["next_bar_open_close_deadline"])
        for slot in (0, 1):
            with self.subTest(slot=slot), self.assertRaisesRegex(SlotExpired, "slot 0 deadline passed"):
                record(self.path, proposal(slot), clock=lambda: deadline)

    def test_nonzero_train_and_gapped_holdouts_do_not_import_prior_proposals(self):
        revised = plan()
        revised["end"] = stamp(START + 16 * STEP)
        revised["gate"].update(train=[1, 5], holdouts=[[6, 10], [11, 15]])
        register(self.path, revised, clock=lambda: START - STEP)
        for slot in range(16):
            record(self.path, proposal(slot), clock=receipt(slot))
        with zipfile.ZipFile(io.BytesIO(export(self.path))) as bundle:
            spec = json.loads(bundle.read("shadow-spec.json"))
            evidence = json.loads(bundle.read("evidence.json"))
            csv = self.root / "gapped.csv"
            csv.write_bytes(bundle.read("bars.csv"))
        self.assertEqual(evidence["reset_bars"], [0, 1, 6, 11])
        self.assertEqual([i for i, action in enumerate(spec["lab_spec"]["agent_actions"]) if action == "defer"],
                         [0, 1, 6, 11])
        bars, digest = read_bars(csv)
        self.assertEqual(evaluate(bars, digest, spec)["uncovered_ranges"], [[0, 1], [5, 6], [10, 11], [15, 16]])

    def test_truncated_tail_cannot_export(self):
        self.complete()
        with sqlite3.connect(self.path) as conn:
            conn.execute("DELETE FROM capture WHERE slot >= ?", (N - 2,))
        current = status(self.path, clock=lambda: START + (N + 1) * STEP)
        self.assertEqual((current["captured"], current["expected"]), (N - 2, N))
        self.assertEqual(current["expired_slot"], N - 2)
        with self.assertRaisesRegex(InvalidInput, "incomplete"):
            export(self.path)

    def test_only_external_checkpoint_detects_a_coherently_rewritten_chain(self):
        self.complete()
        with zipfile.ZipFile(io.BytesIO(export(self.path))) as bundle:
            checkpoint = json.loads(bundle.read("evidence.json"))["journal_head_sha256"]
        with sqlite3.connect(self.path) as conn:
            # Model the local trust boundary: the operator owns the whole DB.
            # No external checkpoint is consulted by the recorder.
            parent = conn.execute("SELECT sha FROM capture WHERE slot=1").fetchone()[0]
            rows = conn.execute("SELECT slot, payload FROM capture WHERE slot>=2 ORDER BY slot").fetchall()
            for slot, encoded in rows:
                payload = json.loads(encoded)
                if slot == 2:
                    payload["proposal"] = "defer"
                payload["previous_sha256"] = parent
                encoded = json_bytes(payload)
                parent = hash_bytes(encoded)
                conn.execute("UPDATE capture SET payload=?, sha=? WHERE slot=?", (encoded, parent, slot))
        with zipfile.ZipFile(io.BytesIO(export(self.path))) as bundle:
            evidence = json.loads(bundle.read("evidence.json"))
            self.assertEqual(evidence["rows"][2]["proposal"], "defer")
            self.assertNotEqual(evidence["journal_head_sha256"], checkpoint)

    def test_pins_plan_even_if_caller_mutates_original_object(self):
        source = plan()
        original = copy.deepcopy(source)
        register(self.path, source, clock=lambda: START - STEP)
        source["model_id"] = "modified"
        captured = record(self.path, proposal(0), clock=receipt(0))
        self.assertEqual(captured["observation"]["feed_id"], original["feed_id"])
        self.assertEqual(status(self.path)["captured"], 1)
