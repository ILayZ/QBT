import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import runner


class Panels(unittest.TestCase):
    def test_refuse_mutation_drift(self):
        for text in ("", "old old"):
            with self.assertRaises(ValueError):
                runner.variants(text, [("first", "old", "new")])

    def test_out_of_domain(self):
        for panel, row in [
            ("budget", [[0, 1, 1, 1], 1]),
            ("holdout", [[1, 2, 0, 1, 1], "return_advantage"]),
            ("schedule", [[2, 1, 0, 0], []]),
            ("seed", [None, 1]),
        ]:
            with self.subTest(panel=panel), self.assertRaises(ValueError):
                runner.validate(panel, [row] * 8)

    def test_no_private_ci(self):
        with (
            patch.dict(os.environ, GITHUB_ACTIONS="true"),
            patch("sys.argv", ["runner", "score", "missing", "pin", "base", "head", "1", "1"]),
            patch.object(runner, "run") as call,
            self.assertRaises(ValueError),
        ):
            runner.main()
        call.assert_not_called()

    def test_unavailable_process(self):
        _, error, _ = runner.execute(".", ["-c", "raise SystemExit(2)"])
        self.assertEqual(error, "probe_error")


def synthetic_suite():
    """Public test data derived from the contracts, separate from the designer suite."""
    return {
        "schedule": [
            [[9, offset, 4, 1], [[i, i + 1] for i in range(7) if (offset + i) % 4 == 0]] for offset in range(20, 28)
        ],
        "holdout": [
            [[33, 17, 33, 17, 9], "return_advantage"],
            [[34, -5, 33, 17, 9], "return_advantage"],
            [[32, 17, 33, 17, 9], "drawdown_reduction_with_bounded_shortfall"],
            [[-9, 19, 33, 17, 9], "drawdown_reduction_with_bounded_shortfall"],
            [[-10, 17, 33, 17, 9], "excess_return_shortfall"],
            [[-15, 18, 33, 17, 9], "excess_return_shortfall"],
            [[32, 16, 33, 17, 9], "neither_threshold_met"],
            [[-8, -2, 33, 17, 9], "neither_threshold_met"],
        ],
        "budget": [[[i, 23, 37, 41], i * 37 + 23 * 41] for i in range(31, 39)],
        "seed": [[i, True] for i in range(20, 28)] + [[False, False], [0, True], [2**64 - 1, True], [2**64, False]],
    }


class ScoreTests(unittest.TestCase):
    def test_synthetic_suite_on_pinned_modules(self):
        suite = synthetic_suite()
        rows, times = runner.run(suite)
        self.assertEqual(len(rows), 20)
        self.assertEqual(len(times), 20)
        for name, (_, _, edits) in runner.PANELS.items():
            group = [r for r in rows if r["panel"] == name]
            self.assertEqual([r["variant"] for r in group], ["original", *(e[0] for e in edits)])
            self.assertEqual(len({r["sha256"] for r in group}), 5)
            for row in group:
                label = row["variant"]
                with self.subTest(panel=name, variant=label):
                    self.assertIsNone(row["error"])
                    self.assertEqual(row["tests"], len(suite[name]))
                    self.assertGreater(times[name + "/" + label], 0)
                    self.assertRegex(row["sha256"], r"^[a-f0-9]{64}$")
                    if label == "original":
                        self.assertEqual(row["failures"], 0)
                    else:
                        self.assertGreater(row["failures"], 0)

    def test_exit_one_preserves_distinct_diagnostics(self):
        for variant, failures, error in (("original", 1, None), ("zero", None, "timeout")):
            row = dict(panel="seed", variant=variant, failures=failures, error=error)
            with (
                self.subTest(variant=variant),
                patch("sys.argv", ["runner", "baseline"]),
                patch.object(runner, "run", return_value=([row], {})),
                redirect_stdout(io.StringIO()) as out,
            ):
                self.assertEqual(runner.main(), 1)
                report = json.loads(out.getvalue().split("RES04_PANEL_SHA256=")[0])
                self.assertEqual(report["baseline"]["rows"], [row])

    @unittest.skipIf(os.environ.get("GITHUB_ACTIONS"), "The score CLI is intentionally offline only")
    def test_offline_score_cli(self):
        head = subprocess.check_output(runner.git("rev-parse", "HEAD"), text=True).strip()
        command = [sys.executable, str(runner.HERE / "runner.py")]
        baseline = subprocess.check_output([*command, "baseline"], text=True)
        raw, marker = baseline.split("RES04_PANEL_SHA256=")
        with tempfile.TemporaryDirectory() as tmp:
            suite = Path(tmp) / "synthetic.json"
            suite.write_bytes(runner.encode(synthetic_suite()))
            result = json.loads(
                subprocess.check_output(
                    [*command, "score", str(suite), runner.sha(suite.read_bytes()), marker.strip(), head, "1", "1"]
                )
            )
        self.assertEqual(result["baseline"], json.loads(raw)["baseline"])
        self.assertEqual(result["baseline_sha256"], marker.strip())
        self.assertEqual(result["supervisor_head"], head)
        self.assertFalse(result["independent"])
        self.assertFalse(result["chronology_verified"])
        self.assertEqual(result["enforcement"], "observe_only")
        self.assertEqual(len(result["private"]), 20)
        for base, private in zip(result["baseline"]["rows"], result["private"], strict=True):
            for key in ("panel", "variant", "sha256"):
                self.assertEqual(base[key], private[key])
            self.assertIsNone(private["error"])
            if private["variant"] == "original":
                self.assertEqual(private["failures"], 0)
