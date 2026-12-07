"""Report-only paired sensitivity, path risk, and canonical CLI replay."""

import copy
import csv
import json
import subprocess
import sys
import tempfile
import unittest
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

from apps.agents.lab import compare
from apps.agents.lab_bootstrap import ORIGIN, _append, _blocks, sample
from apps.agents.lab_gate import encode, evaluate, verify
from apps.agents.lab_report import render_report
from apps.agents.paper import Bar
from apps.agents.tests.test_lab_gate import BARS, SPEC, START


class LabBootstrapTests(unittest.TestCase):
    def test_drawdown_crosses_block_boundaries(self):
        # Both constituent paths have 50% drawdown or less, but the
        # concatenated path falls from 4 to 1 after the two peak blocks.
        first = _blocks([Decimal("4"), Decimal("0.5")], 2, 1)[0]
        second = _blocks([Decimal("0.5"), Decimal("3")], 2, 1)[0]
        self.assertEqual(_append(_append(ORIGIN, first), second).drawdown, Decimal("0.75"))

    def test_identical_realized_paths_have_a_degenerate_zero_range(self):
        events = [{"event": "observation", "bar": i, "twr_index": str(1 + Decimal(i % 11) / 100)}
                  for i in range(64)]
        participants = {"dca": {"events": events}, "agent": {"events": events}}
        diagnostic = sample(participants, "agent", 64, 101, "a" * 64, regular=True)
        self.assertEqual(diagnostic["status"], "available")
        self.assertEqual(diagnostic["block_bars"], 8)
        for metric in ("return_advantage", "drawdown_reduction"):
            self.assertEqual([Decimal(x) for x in diagnostic[metric]], [Decimal(0), Decimal(0)])
        self.assertEqual(sample(participants, "agent", 64, 101, "a" * 64, regular=False)["reason"],
                         "irregular_bar_spacing")
        events[13]["twr_index"] = "0"
        self.assertEqual(sample(participants, "agent", 64, 101, "a" * 64, regular=True)["reason"],
                         "missing_or_unusable_twr")

    def test_small_windows_abstain_without_changing_the_gate_decision(self):
        baseline = evaluate(BARS, "a" * 64, SPEC)
        diagnostic = evaluate(BARS, "a" * 64, SPEC, bootstrap_seed=33)
        self.assertEqual(diagnostic.pop("schema_version"), 3)
        self.assertEqual(diagnostic.pop("bootstrap")["seed"], 33)
        for row in diagnostic["holdouts"]:
            self.assertEqual(row.pop("bootstrap"), {"status": "unavailable", "reason": "fewer_than_64_bars"})
        diagnostic["schema_version"] = 2
        self.assertEqual(diagnostic, baseline)
        self.assertEqual(verify(BARS, "a" * 64, encode(baseline)), encode(baseline))

    def test_v3_cli_and_offline_report(self):
        count = 195
        hours = [Bar(START + timedelta(hours=i), Decimal(100 + (11 * i) % 41),
                     Decimal(95 + (17 * i) % 53)) for i in range(count)]
        spec = copy.deepcopy(SPEC)
        spec["lab_spec"]["agent_actions"] = ["buy" if i % 3 else "defer" for i in range(count)]
        spec.update(train=[0, 65], holdouts=[[65, 130], [130, 195]])
        with tempfile.TemporaryDirectory() as work:
            bars, plan, gate, comparison, report = [
                Path(work) / x for x in ("bars.csv", "spec.json", "gate.json", "comparison.json", "report.html")
            ]
            with bars.open("w", newline="") as sink:
                writer = csv.writer(sink)
                writer.writerow(["timestamp", "open", "close"])
                writer.writerows((b.time, b.open, b.close) for b in hours)
            plan.write_text(json.dumps(spec))

            def gate_cli(*args):
                return subprocess.check_output(
                    [sys.executable, "-m", "apps.agents.lab_gate", args[0], "--bars", str(bars), *args[1:]]
                )

            v3 = gate_cli("run", "--spec", str(plan), "--bootstrap-seed", "42")
            gate.write_bytes(v3)
            self.assertEqual(gate_cli("verify", "--report", str(gate)), v3)
            parsed = json.loads(v3)
            self.assertEqual(parsed["schema_version"], 3)
            self.assertTrue(all(x["bootstrap"]["status"] == "available" for x in parsed["holdouts"]))
            self.assertTrue(any(len(set(x["bootstrap"]["return_advantage"])) == 2 for x in parsed["holdouts"]))
            comp = compare(hours, parsed["dataset_sha256"], spec["lab_spec"])
            comparison.write_text(json.dumps(comp))
            subprocess.run([sys.executable, "-m", "apps.agents.lab_report", "--comparison", str(comparison),
                            "--gate", str(gate), "--output", str(report)], check=True)
            out = report.read_text()
            self.assertIn("Paired holdout sensitivity", out)
            self.assertIn("not confidence intervals", out)
            parsed["holdouts"][0]["bootstrap"]["block_bars"] = 7
            with self.assertRaisesRegex(ValueError, "block size"):
                render_report(comp, parsed)
