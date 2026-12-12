import copy
import json
import subprocess
import unittest
from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from state_parity import compare, run, scenario, verify_case


class StateParityTests(unittest.TestCase):
    def test_exact_discrete_and_finite_financial_fields(self):
        for expected, actual in [
            ({"retries": 1}, {"retries": True}),
            ({"time": 3600}, {"time": D("3600.00000000001")}),
            ({"realized": D(2)}, {"realized": D("NaN")}),
            ({"cash": D(0)}, {"cash": D("Infinity")}),
            ({"position": D(1)}, {"position": None}),
        ]:
            with self.subTest(expected=expected), self.assertRaises(AssertionError):
                compare(expected, actual)

    def test_missing_case_saves_policy_and_expected_rows(self):
        case, expected = scenario("liquidity", 193)
        with TemporaryDirectory() as tmp:
            args = SimpleNamespace(failure_dir=Path(tmp))
            with self.assertRaisesRegex(AssertionError, "liquidity-193"):
                verify_case(case, expected, None, args)
            [bundle] = Path(tmp).iterdir()
            saved = json.loads((bundle / "original.jsonl").read_text())
            self.assertEqual(saved["config"]["execution"], case["config"]["execution"])
            self.assertEqual(json.loads((bundle / "expected.json").read_text())["version"], 1)

    def test_engine_error_keeps_case_id_and_inputs(self):
        case, expected = scenario("next_open", 6)
        actual = {"version": 1, "id": case["id"], "error": "engine panicked: boom"}
        with TemporaryDirectory() as tmp:
            args = SimpleNamespace(failure_dir=Path(tmp))
            with self.assertRaisesRegex(AssertionError, "next_open-6.*engine panicked: boom"):
                verify_case(case, expected, actual, args)
            [bundle] = Path(tmp).iterdir()
            self.assertEqual(json.loads((bundle / "observed.json").read_text()), actual)
            self.assertEqual(json.loads((bundle / "original.jsonl").read_text())["id"], case["id"])

    def test_replay_outcomes_keep_original_mismatch(self):
        expected = {"version": 1, "id": "sample", "bars": [{"cash": 10}]}
        case = {"id": "sample", "bars": [{}], "config": {"execution": {"model": "next_open"}}}
        wrong = copy.deepcopy(expected)
        wrong["bars"][0]["cash"] = 9
        different = dict(expected, bars=[{"cash": 8}])
        for replay, message in [(expected, "possible future-bar dependence"), (wrong, "reproduced on first"),
                                (different, "different mismatch"), (dict(expected, bars=[]), "unexpected trace length"),
                                (None, "prefix replay failed: CalledProcessError")]:
            with self.subTest(message=message), TemporaryDirectory() as tmp:
                output = Path(tmp) / "replay.json"
                output.write_text(json.dumps(replay))
                failure = subprocess.CalledProcessError(1, ["cargo"]) if replay is None else None
                with patch("state_parity.execute", return_value=output, side_effect=failure):
                    with self.assertRaisesRegex(AssertionError, "cash: expected 10, got 9.*" + message):
                        verify_case(case, expected, wrong, SimpleNamespace(failure_dir=Path(tmp), release=False))

    def test_exporter_process_failure_retains_partial_batch(self):
        def abort(work, cases, release):
            (work / "inputs.jsonl").write_text("inputs")
            (work / "outputs.jsonl").write_text("partial")
            raise subprocess.CalledProcessError(1, ["cargo"])

        with TemporaryDirectory() as tmp, patch("state_parity.execute", side_effect=abort):
            with self.assertRaisesRegex(RuntimeError, "batch evidence"):
                run(SimpleNamespace(failure_dir=Path(tmp), release=False))
            [bundle] = Path(tmp).iterdir()
            self.assertEqual((bundle / "outputs.jsonl").read_text(), "partial")
            self.assertEqual((bundle / "inputs.jsonl").read_text(), "inputs")
