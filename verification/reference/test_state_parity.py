import json
import unittest
from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from state_parity import compare, scenario, verify_case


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
