"""Chronological selection and exact replay tests for the Agent Lab gate."""

import copy
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from apps.agents.lab_gate import encode, evaluate, verify
from apps.agents.paper import Bar, InvalidInput

START = datetime(2026, 1, 1, tzinfo=timezone.utc)
BARS = [Bar(START + timedelta(hours=i), Decimal(100 + i), Decimal(100 + i)) for i in range(12)]
SPEC = {
    "version": 1,
    "lab_spec": {
        "version": 1,
        "symbol": "TEST",
        "initial_cash": "1000",
        "contribution": "100",
        "every_bars": 2,
        "max_deferral_bars": 1,
        "fee_fraction": "0.001",
        "slippage_fraction": "0.001",
        "rule_dip_fraction": "0.05",
        "agent_actions": ["buy"] * 4 + ["defer"] * 4 + ["buy", "defer"] * 2,
    },
    "train": [0, 4],
    "holdouts": [[4, 8], [8, 12]],
    "thresholds": {
        "min_bars": 4,
        "min_return_advantage": "0.01",
        "min_drawdown_reduction": "0.02",
        "max_return_shortfall": "0.005",
    },
}


def metrics(twr, dd):
    return {"twr": twr, "max_drawdown": dd, "mean_exposure": "0.1", "fees": "1", "final_equity": "1100"}


class Fixture:
    def __init__(self):
        self.calls = []
        self.scores = {
            0: {"dca": metrics("0", "0.1"), "rule": metrics("0.04", "0.06"), "agent": metrics("0.03", "0.04")},
            4: {"dca": metrics("0.02", "0.1"), "rule": metrics("0.04", "0.1"), "agent": metrics("0.09", "0.05")},
            8: {"dca": metrics("0.02", "0.1"), "rule": metrics("0.016", "0.07"), "agent": metrics("0.2", "0.04")},
        }

    def __call__(self, bars, sha, spec):
        start = int((bars[0].timestamp - START).total_seconds() // 3600)
        self.calls.append((start, len(bars), spec["agent_actions"], sha))
        return {"schema_version": 1, "participants": {k: {"metrics": v} for k, v in self.scores[start].items()}}


class LabGateTests(unittest.TestCase):
    def test_selects_on_train_and_accepts_both_frozen_criteria(self):
        fixture = Fixture()
        result = evaluate(BARS, "a" * 64, SPEC, comparator=fixture)
        self.assertEqual(result["selected"], "rule")  # Agent wins both holdouts but is not selected.
        self.assertEqual(result["verdict"], "review")
        self.assertFalse(result["automatic_promotion"])
        self.assertEqual(
            [x["reason"] for x in result["holdouts"]],
            ["return_advantage", "drawdown_reduction_with_bounded_shortfall"],
        )
        self.assertEqual(fixture.calls[1][2], ["defer"] * 4)
        self.assertEqual(len({record[3] for record in fixture.calls}), 3)
        self.assertTrue(all(x[1] == 4 and x[3] != "a" * 64 for x in fixture.calls))

    def test_one_failed_holdout_rejects_without_reselection(self):
        fixture = Fixture()
        fixture.scores[8]["rule"]["twr"] = "0.001"
        result = evaluate(BARS, "a" * 64, SPEC, comparator=fixture)
        self.assertEqual(result["selected"], "rule")
        self.assertEqual(result["verdict"], "reject")
        self.assertEqual(result["holdouts"][1]["reason"], "excess_return_shortfall")

    def test_training_ties_are_stable_and_holdout_prices_do_not_affect_train_digest(self):
        fixture = Fixture()
        fixture.scores[0]["agent"] = fixture.scores[0]["rule"].copy()
        original = evaluate(BARS, "a" * 64, SPEC, comparator=fixture)
        bars = BARS[:]
        bars[-1] = Bar(bars[-1].timestamp, Decimal(500), Decimal(500))
        edited = evaluate(bars, "b" * 64, SPEC, comparator=fixture)
        self.assertEqual(original["selected"], "rule")
        self.assertEqual(original["train"]["dataset_sha256"], edited["train"]["dataset_sha256"])
        self.assertNotEqual(original["holdouts"][-1]["dataset_sha256"], edited["holdouts"][-1]["dataset_sha256"])

    def test_rejects_bad_windows_and_thresholds_before_comparison(self):
        for key, value in (("holdouts", [[3, 7], [8, 12]]), ("holdouts", [[4, 8]]),
                           ("holdouts", [[8, 12], [4, 8]]), ("train", [False, 4]),
                           ("thresholds", {**SPEC["thresholds"], "min_bars": 1}),
                           ("thresholds", {**SPEC["thresholds"], "min_return_advantage": "0"})):
            with self.subTest(key=key, value=value):
                fixture = Fixture()
                with self.assertRaises(InvalidInput):
                    evaluate(BARS, "a" * 64, {**SPEC, key: value}, comparator=fixture)
                self.assertEqual(fixture.calls, [])

    def test_rejects_repeated_timestamps_across_window_boundaries(self):
        bars = BARS[:]
        bars[4] = Bar(bars[3].timestamp, bars[4].open, bars[4].close)
        fixture = Fixture()
        with self.assertRaisesRegex(InvalidInput, "strictly increase"):
            evaluate(bars, "a" * 64, SPEC, comparator=fixture)
        self.assertEqual(fixture.calls, [])

    def test_exact_replay_rejects_tampered_metrics_or_different_source(self):
        fixture = Fixture()
        original = evaluate(BARS, "a" * 64, copy.deepcopy(SPEC), comparator=fixture)
        data = encode(original)
        self.assertEqual(verify(BARS, "a" * 64, data, comparator=fixture), data)
        with self.assertRaisesRegex(InvalidInput, "dataset mismatch"):
            verify(BARS, "b" * 64, data, comparator=fixture)
        original["holdouts"][0]["passed"] = False
        with self.assertRaisesRegex(InvalidInput, "canonical"):
            verify(BARS, "a" * 64, encode(original), comparator=fixture)
