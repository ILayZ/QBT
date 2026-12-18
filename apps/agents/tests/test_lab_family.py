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
        report = review(plan, ledger, pin)
        self.assertEqual(report["status"], "invalidated")
        self.assertFalse(report["screen_results_available"])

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

    def test_checkpoint_retains_prior_outcomes_and_invalidation(self):
        plan, ledger, pin = fixture()
        previous = copy.deepcopy(ledger)
        previous["screening_outcomes"].pop()
        previous_pin = digest(canonical(previous))
        with self.assertRaisesRegex(ValueError, "must be supplied together"):
            review(plan, ledger, pin, previous_ledger=previous)
        with self.assertRaisesRegex(ValueError, "operator-supplied digest"):
            review(plan, ledger, pin, previous_ledger=previous, previous_pin="f" * 64)
        report = review(plan, ledger, pin, previous_ledger=previous, previous_pin=previous_pin)
        self.assertTrue(report["ledger_continuity_checked"])
        self.assertEqual(report["previous_ledger_sha256"], previous_pin)
        for mutation in (lambda rows: rows.pop(0), lambda rows: rows[0].update(outcome="rejected")):
            rewritten = copy.deepcopy(ledger)
            mutation(rewritten["screening_outcomes"])
            with self.assertRaisesRegex(ValueError, "outcomes cannot be removed or changed"):
                review(plan, rewritten, pin, previous_ledger=previous, previous_pin=previous_pin)
        previous["invalidation"] = {"reason": "unregistered_search", "evidence_sha256": "a" * 64}
        with self.assertRaisesRegex(ValueError, "invalidation cannot be cleared"):
            review(plan, ledger, pin, previous_ledger=previous, previous_pin=digest(canonical(previous)))

    def test_report_flags_shared_evidence_and_unverified_sources(self):
        plan, ledger, pin = fixture()
        ledger["screening_outcomes"][1]["evidence_sha256"] = ledger["screening_outcomes"][0]["evidence_sha256"]
        report = review(plan, ledger, pin)
        self.assertEqual(report["unique_evidence_digests"], 2)
        self.assertEqual(report["reused_evidence_digest_references"], 1)
        self.assertEqual(report["pin_source"], "operator_supplied")
        self.assertFalse(report["preregistration_binding_verified"])
        self.assertFalse(report["trial_evidence_verified"])
        self.assertFalse(report["ledger_continuity_checked"])
        reordered = dict(reversed(list(ledger.items())))
        self.assertEqual(review(plan, reordered, pin)["ledger_sha256"], report["ledger_sha256"])

    def test_invalid_reason_digest_and_pin_fail_closed(self):
        plan, ledger, pin = fixture()
        for bad in (pin.upper(), "not-a-digest"):
            with self.assertRaisesRegex(ValueError, "independently retained"):
                review(plan, ledger, bad)
        for reason, evidence in (("invented", "a" * 64), ("unregistered_search", "invalid")):
            ledger["invalidation"] = {"reason": reason, "evidence_sha256": evidence}
            with self.assertRaisesRegex(ValueError, "invalid invalidation"):
                review(plan, ledger, pin)

    def test_adjacent_windows_are_allowed(self):
        plan, _, _ = fixture()
        plan["windows"]["validation"][0] = 40
        plan["windows"]["final"][0] = 80
        validate_plan(plan)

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
            plan["trials"] = []
            plan_path.write_text(json.dumps(plan))
            rejected = subprocess.run([*command, "freeze", "--plan", str(plan_path)], capture_output=True)
            self.assertEqual((rejected.returncode, rejected.stdout), (2, b""))


if __name__ == "__main__":
    unittest.main()
