"""Chronological selection and exact replay tests for the Agent Lab gate."""

import copy
import json
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from apps.agents.lab import compare
from apps.agents.lab_gate import LEGACY_GATE_KIND, encode, evaluate, verify
from apps.agents.paper import Bar, InvalidInput, read_bars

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

    def __call__(self, bars, sha, spec, *, start_bar):
        start = int((bars[0].timestamp - START).total_seconds() // 3600)
        self.calls.append((start, len(bars), spec["agent_actions"], sha, start_bar))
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

    def test_reports_leading_internal_and_trailing_uncovered_bars(self):
        bars = [Bar(START + timedelta(hours=i), Decimal(100), Decimal(100)) for i in range(20)]
        spec = copy.deepcopy(SPEC)
        spec["lab_spec"]["agent_actions"] = ["defer"] * len(bars)
        spec["train"] = [1, 5]
        spec["holdouts"] = [[7, 11], [14, 18]]
        report = evaluate(bars, "a" * 64, spec)
        self.assertEqual(report["uncovered_ranges"], [[0, 1], [5, 7], [11, 14], [18, 20]])
        self.assertEqual(verify(bars, "a" * 64, encode(report)), encode(report))


    def test_holdout_contributions_stay_on_full_sample_calendar(self):
        bars = [Bar(START + timedelta(hours=i), Decimal(100), Decimal(100)) for i in range(25)]
        spec = copy.deepcopy(SPEC)
        spec["lab_spec"].update(every_bars=3, agent_actions=["defer"] * len(bars))
        spec["train"] = [0, 7]
        spec["holdouts"] = [[7, 15], [16, 25]]
        schedule = []
        full = compare(bars, "a" * 64, spec["lab_spec"])
        full_bars = {p["bar"] for p in full["schedule"]}

        def inspect(bars, sha, spec, *, start_bar):
            artifact = compare(bars, sha, spec, start_bar=start_bar)
            schedule.append([start_bar + p["bar"] for p in artifact["schedule"]])
            return artifact

        evaluate(bars, "a" * 64, spec, comparator=inspect)
        self.assertEqual(schedule, [[0, 3], [9, 12], [18, 21]])
        self.assertTrue(all(set(window) <= full_bars for window in schedule))
        spec["lab_spec"]["every_bars"] = 25
        with self.assertRaisesRegex(InvalidInput, "no aligned contribution"):
            evaluate(bars, "a" * 64, spec)

    def test_idle_cash_can_change_an_absolute_holdout_threshold_result(self):
        fixture = Path(__file__).resolve().parents[1] / "examples" / "agent-lab"
        bars, digest = read_bars(fixture / "bars.csv")
        spec = json.loads((fixture / "shadow-spec.json").read_text())
        spec["lab_spec"]["initial_cash"] = "100"
        funded = evaluate(bars, digest, spec)
        spec["lab_spec"]["initial_cash"] = "100000"
        reserve_heavy = evaluate(bars, digest, spec)
        self.assertEqual(funded["selected"], reserve_heavy["selected"])
        self.assertTrue(funded["holdouts"][-1]["passed"])
        self.assertFalse(reserve_heavy["holdouts"][-1]["passed"])

    def test_training_ranks_challengers_even_if_dca_wins_training(self):
        fixture = Fixture()
        fixture.scores[0]["dca"]["twr"] = "0.2"
        result = evaluate(BARS, "a" * 64, SPEC, comparator=fixture)
        self.assertEqual(result["verdict"], "review")
        self.assertEqual(result["selected"], "rule")
        self.assertEqual(len(fixture.calls), 3)
        # Aligned/legacy offsets are the same for this fixture's even windows.
        result.update(schema_version=1, kind=LEGACY_GATE_KIND)
        del result["uncovered_ranges"]
        self.assertEqual(verify(BARS, "a" * 64, encode(result), comparator=fixture), encode(result))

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
