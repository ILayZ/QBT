"""Synthetic and CLI checks; no market data or model calls."""

import copy
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from apps.agents.lab_family import LEDGER, PLAN, canonical, digest, review, validate_plan


def fixture():
    # A repeated search remains a separate trial even for identical config and seed.
    plan = {
        "schema": PLAN,
        "family": "synthetic-01",
        "code_commit": "0" * 40,
        "dataset_sha256": "1" * 64,
        "selection_sha256": "2" * 64,
        "windows": {"train": [0, 40], "validation": [45, 80], "final": [90, 125]},
        "trials": [
            {"trial": name, "candidate_sha256": candidate * 64, "seed": 42, "dependence_group": group}
            for name, candidate, group in [("a", "3", "related"), ("repeat", "3", "related"), ("b", "4", "other")]
        ],
    }
    pin = digest(canonical(plan))
    ledger = {
        "schema": LEDGER,
        "plan_sha256": pin,
        "invalidation": None,
        "screening_outcomes": [
            {"trial": name, "outcome": kind, "evidence_sha256": str(i + 5) * 64}
            for i, (name, kind) in enumerate([("a", "completed"), ("repeat", "failed"), ("b", "rejected")])
        ],
    }
    return plan, ledger, pin


class LabFamilyTest(unittest.TestCase):
    def test_repeat_and_failed_trials_count_without_inferred_independence(self):
        plan, ledger, pin = fixture()
        report = review(plan, ledger, pin)
        self.assertEqual(report["status"], "screening_accounted")
        self.assertEqual(report["planned_trials"], 3)
        self.assertEqual(report["unique_candidate_digests"], 2)
        self.assertEqual(report["outcomes"], {"completed": 1, "failed": 1, "rejected": 1})
        self.assertIsNone(report["effective_independent_trials"])
        self.assertFalse(report["promotion_authorized"])
        self.assertFalse(report["holdout_access_verified"])

    def test_missing_trials_not_accounted(self):
        plan, ledger, pin = fixture()
        ledger["screening_outcomes"].pop(1)
        report = review(plan, ledger, pin)
        self.assertEqual(report["status"], "incomplete")
        self.assertEqual(report["pending_trials"], ["repeat"])

    def test_declared_early_peek_invalidates_even_complete_ledger(self):
        plan, ledger, pin = fixture()
        ledger["invalidation"] = {"reason": "early_holdout_access", "evidence_sha256": "f" * 64}
        self.assertEqual(review(plan, ledger, pin)["status"], "invalidated")

    def test_changed_plan_rejected_even_with_rewritten_ledger(self):
        plan, ledger, pin = fixture()
        plan["trials"][0]["seed"] = 43
        ledger["plan_sha256"] = digest(canonical(plan))
        with self.assertRaisesRegex(ValueError, "independently retained"):
            review(plan, ledger, pin)

    def test_unregistered_duplicate_and_wrong_plan_outcomes_rejected(self):
        for other in ("unregistered", "b"):
            plan, ledger, pin = fixture()
            ledger["screening_outcomes"][0]["trial"] = other
            with self.assertRaisesRegex(ValueError, "unregistered or duplicate"):
                review(plan, ledger, pin)
        plan, ledger, pin = fixture()
        ledger["plan_sha256"] = "0" * 64
        with self.assertRaisesRegex(ValueError, "does not match"):
            review(plan, ledger, pin)

    def test_overlap_invalid_seed_duplicate_id_and_extra_fields_rejected(self):
        plan, _, _ = fixture()
        for change in (
            lambda p: p["windows"].update(final=[79, 125]),
            lambda p: p["trials"][0].update(seed=True),
            lambda p: p["trials"][0].update(trial="b"),
            lambda p: p.update(unexpected=True),
        ):
            mutated = copy.deepcopy(plan)
            change(mutated)
            with self.assertRaises(ValueError):
                validate_plan(mutated)

    def test_offline_cli_round_trip_and_exit_statuses(self):
        plan, ledger, pin = fixture()
        command = [sys.executable, "-m", "apps.agents.lab_family"]
        with tempfile.TemporaryDirectory() as raw_dir:
            directory = Path(raw_dir)
            plan_path, log_path = directory / "plan.json", directory / "ledger.json"
            plan_path.write_text(json.dumps(plan, indent=2))
            frozen = subprocess.run(
                [*command, "freeze", "--plan", str(plan_path)], capture_output=True, check=True
            )
            self.assertEqual(frozen.stdout, canonical(plan))
            args = [*command, "review", "--plan", str(plan_path), "--ledger", str(log_path),
                    "--expected-plan-sha256", pin]
            log_path.write_text(json.dumps(ledger, indent=2))
            checked = subprocess.run(args, capture_output=True, check=True)
            self.assertEqual(json.loads(checked.stdout)["status"], "screening_accounted")
            ledger["screening_outcomes"].pop()
            log_path.write_text(json.dumps(ledger))
            self.assertEqual(subprocess.run(args, capture_output=True, check=False).returncode, 3)
            log_path.write_text('{"schema":"qbt-lab-family-ledger-v1","schema":"duplicate"}')
            self.assertEqual(subprocess.run(args, capture_output=True, check=False).returncode, 2)


if __name__ == "__main__":
    unittest.main()
