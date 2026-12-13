import unittest
from unittest.mock import patch

import acceptance_replay as runner
from check_pr_evidence import policy, strict_load


class ReplayTests(unittest.TestCase):
    def setUp(self):
        self.base = "a" * 40
        with patch.object(runner, "now", return_value="2026-12-13T01:00:00Z"):
            self.record = runner.register(self.base, 42, 1)
        self.args = [self.record, runner.pin(self.record), self.base, 42, 1, "2026-12-13T01:00:01Z"]

    def test_bound_registration(self):
        self.assertEqual(runner.validate(*self.args), strict_load(runner.FIXTURE / "cases.json"))
        self.assertEqual(policy(["scripts/acceptance_replay.py"])[0], "high")
        for index, wrong in [(1, "f" * 64), (2, "b" * 40), (3, 43), (4, 2), (5, self.record["recorded_at"])]:
            args = self.args.copy()
            args[index] = wrong
            with self.subTest(index=index), self.assertRaises(ValueError):
                runner.validate(*args)

    def test_wrong_checkout(self):
        with patch.object(runner.subprocess, "check_output", return_value="b" * 40), self.assertRaises(ValueError):
            runner.source(".", self.base)

    def test_no_empty_or_inapplicable_control(self):
        with self.assertRaises(ValueError):
            runner.replay(b"", [])
        with self.assertRaises(ValueError):
            runner.replay(b"", runner.validate(*self.args))

    def test_failed_baseline_and_probe_errors_propagate(self):
        for result in (["invalid"], RuntimeError("probe failed")):
            with patch.object(runner, "isolated", side_effect=[result]), self.assertRaises((ValueError, RuntimeError)):
                runner.replay(b"if positive and number == ZERO:", runner.validate(*self.args))

    def test_mismatch_scored_outside_probe(self):
        cases = runner.validate(*self.args)
        clean = ["1.25", *[case["expected"] for case in cases]]
        mutant = clean.copy()
        mutant[2] = "0.00000000"
        with patch.object(runner, "isolated", side_effect=[clean, mutant]):
            self.assertEqual(runner.replay(b"if positive and number == ZERO:", cases), {"candidate": [], "seeded": [1]})
