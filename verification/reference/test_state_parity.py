import copy
import io
import json
import subprocess
import unittest
from contextlib import redirect_stdout
from datetime import datetime
from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from state_parity import (
    classified_probes,
    compare,
    generated,
    oracle_support,
    run,
    scenario,
    unsupported_cases,
    verify_case,
    verify_unsupported,
)


def valid_probe_rows(case):
    return [{
        "timestamp": int(datetime.fromisoformat(bar["timestamp"]).timestamp()),
        "cash": D(100), "position": D(0), "equity": D(100), "realized": D(0),
        "unrealized": D(0), "reserve": D(0), "pending": None, "events": [], "signal": None,
    } for bar in case["bars"]]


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

    def test_oracle_support_classifies_cases_by_content(self):
        self.assertIsNone(oracle_support(scenario("next_open", 0)[0]))
        self.assertIsNone(oracle_support(scenario("liquidity", 0)[0]))
        self.assertEqual(
            [reason for reason, _ in classified_probes()],
            ["unbounded_daily_allowance", "non_hourly_bars", "unmodeled_strategy", "external_cash_flows"],
        )

    def test_valid_engine_probes_are_counted_separately_from_oracle_matches(self):
        def fake_engine(work, cases, release):
            expected_by_id = {c["id"]: e for c, e in generated(args)}
            output = work / "outputs.jsonl"
            with output.open("w") as stream:
                for case in cases:
                    observed_ids.append(case["id"])
                    trace = expected_by_id.get(case["id"], {
                        "id": case["id"], "version": case["version"], "bars": valid_probe_rows(case),
                    })
                    print(json.dumps(trace, default=float), file=stream)
            return output

        with TemporaryDirectory() as tmp:
            args = SimpleNamespace(next_open=1, liquidity=0, seed=0, failure_dir=Path(tmp), release=False)
            observed_ids = []
            with patch("state_parity.execute", side_effect=fake_engine), redirect_stdout(io.StringIO()) as summary:
                run(args)
            self.assertEqual(len(observed_ids), 6)
            self.assertEqual(len(set(observed_ids)), 6)
            self.assertIn("2 cases matched (1 frozen, 1 next-open, 0 liquidity)", summary.getvalue())
            self.assertIn("4 unsupported by the oracle (external_cash_flows=1, non_hourly_bars=1, "
                          "unbounded_daily_allowance=1, unmodeled_strategy=1), not compared", summary.getvalue())

    def test_engine_error_in_unsupported_probe_fails_and_keeps_reason(self):
        def rejecting_engine(work, cases, release):
            consumed = list(cases)
            supported, expected = next(generated(args))
            probe = consumed[1]
            self.assertEqual(consumed[0]["id"], supported["id"])
            self.assertEqual(probe["id"], unsupported_cases()[0]["id"])
            output = work / "outputs.jsonl"
            trace_error = {"id": probe["id"], "version": probe["version"], "error": "invalid engine fixture"}
            output.write_text(json.dumps(expected, default=float) + "\n" + json.dumps(trace_error) + "\n")
            return output

        with TemporaryDirectory() as tmp:
            args = SimpleNamespace(next_open=0, liquidity=0, seed=0, failure_dir=Path(tmp), release=False)
            with patch("state_parity.execute", side_effect=rejecting_engine):
                with self.assertRaisesRegex(AssertionError, "engine rejected out-of-domain probe"):
                    run(args)
            [bundle] = Path(tmp).iterdir()
            self.assertEqual(json.loads((bundle / "expected.json").read_text()), {
                "oracle": "unsupported", "reason": "unbounded_daily_allowance",
            })

    def test_unsupported_probe_rejects_bad_envelope_identity_length_and_nonfinite_rows(self):
        reason, case = classified_probes()[0]
        rows = valid_probe_rows(case)
        for label, actual, message in [
            ("missing_line", None, "invalid versioned trace envelope"),
            ("id_mismatch", {"version": case["version"], "id": "wrong-id", "bars": rows}, "id: expected"),
            ("bars_length", {"version": case["version"], "id": case["id"], "bars": rows[:-1]}, "trace length mismatch"),
            ("null_row", {"version": case["version"], "id": case["id"], "bars": [None, *rows[1:]]},
             "missing trace row"),
            ("missing_fields", {"version": case["version"], "id": case["id"], "bars": [{}, *rows[1:]]},
             "trace row fields differ"),
            ("wrong_timestamp", {"version": case["version"], "id": case["id"],
                                 "bars": [{**rows[0], "timestamp": rows[1]["timestamp"]}, *rows[1:]]},
             "bar\\[0\\].timestamp"),
            ("nonfinite_cash", {"version": case["version"], "id": case["id"],
                                "bars": [{**rows[0], "cash": None}, *rows[1:]]},
             "bar\\[0\\].cash: expected finite number"),
            ("nan_equity", {"version": case["version"], "id": case["id"],
                            "bars": [{**rows[0], "equity": D("NaN")}, *rows[1:]]},
             "bar\\[0\\].equity: expected finite number"),
        ]:
            with self.subTest(label=label), TemporaryDirectory() as tmp:
                args = SimpleNamespace(failure_dir=Path(tmp))
                with self.assertRaisesRegex(AssertionError, message):
                    verify_unsupported(case, reason, actual, args)
