"""Preregistered sensitivity requirements are fail-closed and replayable."""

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
from apps.agents.lab_gate import classify_with_sensitivity, encode, evaluate, validate_gate_plan, verify
from apps.agents.lab_report import render_report
from apps.agents.paper import Bar, InvalidInput, read_bars
from apps.agents.tests.test_lab_gate import SPEC, START


def fixture():
    bars = [Bar(START + timedelta(hours=i), Decimal(100), Decimal(100)) for i in range(168)]
    spec = copy.deepcopy(SPEC)
    spec["lab_spec"].update(agent_actions=["buy"] * len(bars), fee_fraction="0", slippage_fraction="0")
    spec.update(version=2, train=[0, 40], holdouts=[[40, 104], [104, 168]],
                evidence={"seed": 42, "min_holdouts": 2, "min_total_holdout_bars": 128})
    return bars, spec


class LabEvidenceTests(unittest.TestCase):
    def test_point_estimates_and_tail_must_pass_the_same_route(self):
        bars, spec = fixture()
        plan = validate_gate_plan(spec, len(bars))
        # Return point estimate passes; sensitivity instead supports the drawdown route.
        diagnostic = {"status": "available", "return_advantage": ["0", "0.03"],
                      "drawdown_reduction": ["0.02", "0.05"]}
        self.assertEqual(classify_with_sensitivity(Decimal(".02"), Decimal(".03"), plan, diagnostic),
                         (True, "drawdown_reduction_with_bounded_shortfall"))
        self.assertEqual(classify_with_sensitivity(Decimal(".02"), Decimal(".01"), plan, diagnostic),
                         (False, "sensitivity_threshold_not_met"))
        self.assertEqual(classify_with_sensitivity(Decimal(".02"), Decimal(".03"), plan,
                                                  {"status": "unavailable"}),
                         (False, "sensitivity_unavailable"))
        diagnostic["return_advantage"][0] = "0.01"
        self.assertEqual(classify_with_sensitivity(Decimal(".01"), Decimal(0), plan, diagnostic),
                         (True, "return_advantage"))
        diagnostic["return_advantage"][0] = "-0.006"
        self.assertEqual(classify_with_sensitivity(Decimal(".02"), Decimal(".03"), plan, diagnostic),
                         (False, "sensitivity_threshold_not_met"))

    def test_inadequate_coverage_and_seed_override_are_rejected(self):
        bars, spec = fixture()
        for changes, error in (
            ({"min_holdouts": 3}, "declared evidence coverage"),
            ({"min_total_holdout_bars": 129}, "declared evidence coverage"),
            ({"seed": True}, "unsigned 64-bit"),
        ):
            with self.subTest(changes=changes), self.assertRaisesRegex(InvalidInput, error):
                evaluate(bars, "a" * 64, {**spec, "evidence": {**spec["evidence"], **changes}})
        with self.assertRaisesRegex(InvalidInput, "pins the bootstrap seed"):
            evaluate(bars, "a" * 64, spec, bootstrap_seed=99)
        with self.assertRaisesRegex(InvalidInput, "64 bars in every holdout"):
            evaluate(bars, "a" * 64, {**spec, "holdouts": [[40, 103], [103, 168]]})

    def test_identical_realized_paths_reject_and_cli_replays_exactly(self):
        bars, spec = fixture()
        with tempfile.TemporaryDirectory() as root:
            data, plan, verdict = (Path(root) / name for name in ("bars.csv", "spec.json", "gate.json"))
            with data.open("w", newline="") as sink:
                writer = csv.writer(sink)
                writer.writerow(("timestamp", "open", "close"))
                writer.writerows((b.time, b.open, b.close) for b in bars)
            plan.write_text(json.dumps(spec))

            def gate(*args):
                return subprocess.check_output(
                    [sys.executable, "-m", "apps.agents.lab_gate", args[0], "--bars", str(data), *args[1:]]
                )

            override = subprocess.run(
                [sys.executable, "-m", "apps.agents.lab_gate", "run", "--bars", str(data),
                 "--spec", str(plan), "--bootstrap-seed", "43"], capture_output=True, check=False,
            )
            self.assertEqual(override.returncode, 2)
            self.assertEqual(override.stdout, b"")
            self.assertIn(b"gate spec v2 pins the bootstrap seed", override.stderr)
            result = gate("run", "--spec", str(plan))
            verdict.write_bytes(result)
            self.assertEqual(gate("verify", "--report", str(verdict)), result)
            doc = json.loads(result)
            self.assertEqual((doc["schema_version"], doc["verdict"], doc["automatic_promotion"]),
                             (4, "reject", False))
            for row in doc["holdouts"]:
                self.assertEqual(row["bootstrap"]["return_advantage"], ["0", "0"])
                self.assertEqual(row["bootstrap"]["drawdown_reduction"], ["0", "0"])
                self.assertFalse(row["passed"])
            _, sha = read_bars(data)
            comparison = compare(bars, sha, spec["lab_spec"])
            html = render_report(comparison, doc)
            self.assertIn("128 holdout bars in total", html)
            self.assertIn("not confidence intervals", html)
            doc["bootstrap"]["seed"] = 43
            with self.assertRaisesRegex(ValueError, "seed disagrees"):
                render_report(comparison, doc)
            with self.assertRaisesRegex(InvalidInput, "differs from canonical"):
                verify(bars, sha, encode(doc))
