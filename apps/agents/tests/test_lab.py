"""Deterministic cash-flow and causality tests for the Agent Lab comparator."""

import json
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal, DivisionByZero
from pathlib import Path
from unittest.mock import patch

from apps.agents.lab import compare, verify_report
from apps.agents.paper import Bar, InvalidInput, json_bytes

D = Decimal


def bars_from(values):
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    return [Bar(base + timedelta(hours=i), D(o), D(c)) for i, (o, c) in enumerate(values)]


def spec(size, **updates):
    return {
        "version": 1, "symbol": "BTC", "initial_cash": "100", "contribution": "100", "every_bars": 2,
        "max_deferral_bars": 1, "fee_fraction": "0", "slippage_fraction": "0", "rule_dip_fraction": "0.1",
        "agent_actions": ["defer"] * size, **updates,
    }


class AgentLabTests(unittest.TestCase):
    def setUp(self):
        self.bars = bars_from([("100", "100"), ("90", "80"), ("200", "200"), ("100", "100"), ("80", "80")])

    def test_equal_funding_deadlines_and_execution_at_next_open(self):
        artifact = compare(self.bars, "a" * 64, spec(len(self.bars)))
        self.assertEqual(artifact["schedule"], [{"bar": 0, "due_bar": 2}, {"bar": 2, "due_bar": 4}])
        dca, rule, agent = (artifact["participants"][x] for x in ("dca", "rule", "agent"))
        self.assertEqual([x["metrics"]["contributed"] for x in (dca, rule, agent)], ["200"] * 3)
        for participant, expected in ((dca, [(1, "90"), (3, "100")]), (rule, [(2, "200"), (4, "80")]),
                                      (agent, [(2, "200"), (4, "80")])):
            self.assertEqual(
                [(e["bar"], e["price"]) for e in participant["events"] if e["event"] == "fill"], expected,
            )
        self.assertEqual(agent["metrics"]["forced"], 2)
        self.assertEqual(rule["metrics"]["forced"], 1)

    def test_expenses_are_inside_each_contribution_and_do_not_spend_initial_cash(self):
        artifact = compare(self.bars, "a" * 64, spec(5, fee_fraction="0.05", slippage_fraction="0.1"))
        for participant in artifact["participants"].values():
            fills = [e for e in participant["events"] if e["event"] == "fill"]
            self.assertTrue(all(D(e["notional"]) + D(e["fee"]) <= 100 for e in fills))
            self.assertTrue(all(D(e["cash_after"]) >= 100 for e in fills))
            self.assertTrue(all(D(e["price"]) == D(e["open"]) * D("1.1") for e in fills))
            self.assertEqual(D(participant["metrics"]["fees"]), sum(D(e["fee"]) for e in fills))
        dca = artifact["participants"]["dca"]["metrics"]
        self.assertGreater(D(dca["fees"]), 0)
        self.assertGreater(D(dca["slippage_cost"]), 0)

    def test_open_gap_return_is_measured_before_external_contribution(self):
        inputs = bars_from([("10", "10"), ("10", "10"), ("5", "5"), ("5", "5")])
        artifact = compare(inputs, "a" * 64, spec(4, max_deferral_bars=0))
        got = artifact["participants"]["dca"]["metrics"]
        # At open 2, the ten held units lose fifty before the new hundred arrives.
        self.assertEqual(got["twr"], "-0.25")
        self.assertEqual(got["max_drawdown"], "0.25")
        self.assertEqual(got["final_equity"], "250")

    def test_flat_bars_remove_external_flows_from_return_and_drawdown(self):
        inputs = bars_from([("10", "10")] * 5)
        artifact = compare(inputs, "a" * 64, spec(5))
        for participant in artifact["participants"].values():
            got = participant["metrics"]
            self.assertEqual((got["twr"], got["max_drawdown"], got["final_equity"]), ("0", "0", "300"))

    def test_report_and_dataset_tampering_are_rejected(self):
        artifact = compare(self.bars, "a" * 64, spec(5))
        serialized = json_bytes(artifact) + b"\n"
        self.assertEqual(verify_report(self.bars, "a" * 64, serialized), serialized)
        with self.assertRaises(InvalidInput):
            verify_report(self.bars, "b" * 64, serialized)
        artifact["participants"]["dca"]["metrics"]["final_equity"] = "0"
        with self.assertRaises(InvalidInput):
            verify_report(self.bars, "a" * 64, json_bytes(artifact) + b"\n")

    def test_idle_proposals_preserve_actions_without_changing_execution(self):
        actions = ["defer", "defer", "buy", "buy", "defer"]
        artifact = compare(self.bars, "a" * 64, spec(5, agent_actions=actions))
        self.assertEqual(artifact["schema_version"], 2)
        events = artifact["participants"]["agent"]["events"]
        idle = [e for e in events if e["event"] == "proposal"]
        self.assertEqual(
            [(e["bar"], e["proposal"], e["outcome"]) for e in idle],
            [(3, "buy", "idle"), (4, "defer", "idle")],
        )
        self.assertEqual([e["bar"] for e in events if e["event"] == "fill"], [2, 3])
        artifact["schema_version"] = 1
        del artifact["dataset"]["start_bar"]
        for participant in artifact["participants"].values():
            participant["events"] = [e for e in participant["events"] if e["event"] != "proposal"]
            for event in participant["events"]:
                if event["event"] == "decision":
                    event["action"] = event["proposal"]
        legacy = json_bytes(artifact) + b"\n"
        self.assertEqual(verify_report(self.bars, "a" * 64, legacy), legacy)

    def test_larger_idle_cash_dilutes_account_returns_and_exposure(self):
        bars = bars_from([("10", "10"), ("10", "20"), ("20", "20")])
        low, high = [
            compare(bars, "a" * 64, spec(3, initial_cash=cash, max_deferral_bars=0))["participants"]["dca"]["metrics"]
            for cash in ("100", "10000")
        ]
        self.assertEqual(low["gross_invested"], high["gross_invested"])
        self.assertEqual(low["twr"], "0.5")
        self.assertGreater(D(low["twr"]), D(high["twr"]))
        self.assertGreater(D(low["mean_exposure"]), D(high["mean_exposure"]))

    def test_arithmetic_fault_cannot_produce_a_replayable_artifact(self):
        # Exercise the simulation context independently of spec validation.
        with patch("apps.agents.lab.parse_decimal", return_value=D("-1")), self.assertRaises(DivisionByZero):
            compare(self.bars, "a" * 64, spec(5))

    def test_bad_actions_and_incomplete_schedule_are_rejected(self):
        for bad in (
            spec(5, agent_actions=["buy"]), spec(5, max_deferral_bars=4), spec(5, every_bars=True),
            spec(5, extra="unsupported"), spec(5, contribution="0"),
        ):
            with self.subTest(bad=bad), self.assertRaises(InvalidInput):
                compare(self.bars, "a" * 64, bad)

    def test_large_deferral_overlap_is_bounded_before_simulation(self):
        bars = bars_from([("10", "10")] * 1000)
        settings = spec(1000, every_bars=1, max_deferral_bars=500)
        with self.assertRaisesRegex(InvalidInput, "decisions per policy"):
            compare(bars, "a" * 64, settings)

    def test_cli_pipeline(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            bars = directory / "bars.csv"
            bars.write_text("timestamp,open,close\n" + "".join(f"{b.time},{b.open},{b.close}\n" for b in self.bars))
            settings = directory / "spec.json"
            settings.write_text(json.dumps(spec(5)))
            cli = [sys.executable, "-m", "apps.agents.lab"]
            record = subprocess.check_output([*cli, "run", "--bars", str(bars), "--spec", str(settings)])
            report = directory / "report.json"
            report.write_bytes(record)
            self.assertEqual(
                subprocess.check_output([*cli, "replay", "--bars", str(bars), "--report", str(report)]), record,
            )


if __name__ == "__main__":
    unittest.main()
