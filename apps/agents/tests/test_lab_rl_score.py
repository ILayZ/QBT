"""Known-answer cases for the walk-forward scoring layer, no ML installation."""

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from apps.agents.finrl_cpu.evaluate import locked, main, matched
from apps.agents.lab_prereg import digest
from apps.agents.lab_rl_pair import pair
from apps.agents.lab_rl_score import ALGORITHMS, costs, paired, panel
from apps.agents.paper import load_json, read_bars
from apps.agents.tests.test_lab_rl_pair import fixture


class ScoreTests(unittest.TestCase):
    def test_ties_losses_and_incomplete_tails(self):
        fold = {"dca": [1] * 142, ALGORITHMS[0]: [1] * 142, ALGORITHMS[1]: [0.5] * 142,
                ALGORITHMS[2]: [0.95] * 70 + [0.99] * 70 + [9999] * 2}
        report = paired([fold])
        self.assertEqual(report["complete_blocks"], 20)
        self.assertEqual(report["trailing_tranches_by_fold"], [2])
        tie, loss, varied = report["intervals"].values()
        self.assertEqual(tie["delta_bps"], 0)
        self.assertEqual(loss["delta_bps"], -5000)
        self.assertEqual(loss["verdict"], "inconclusive")
        self.assertIsNone(tie["ci_bps"])
        self.assertEqual(varied["verdict"], "ruled-out")
        self.assertLess(varied["ci_bps"][1], 0)

    def test_short_folds_and_missing_cost(self):
        tiny = {key: [1] * 6 for key in ["dca", *ALGORITHMS]}
        self.assertEqual(paired([tiny] * 30)["complete_blocks"], 0)
        self.assertIsNone(costs([1, None], 0, 0, 2)["hypothetical_net_rl_vs_llm_usd"])
        self.assertIsNone(costs([1], None, 0, 2)["hypothetical_net_rl_vs_llm_usd"])
        self.assertEqual(costs([1], 0.5, 0.25, 2)["hypothetical_net_rl_vs_llm_usd"], 2.25)
        self.assertIsNone(costs([1], 0.5, 0.25, 2)["verified_net_rl_vs_llm_usd"])
        with self.assertRaisesRegex(ValueError, "invalid cost"):
            costs([-1], 0, 0, 2)
        with self.assertRaisesRegex(ValueError, "failed"):
            locked({"status": "failed"}, {}, {}, {}, 0)

    def test_invalid_matched_does_not_block_independent_panel(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "fixture"
            fixture(source)
            pins = load_json((source / "pins.json").read_text())
            (root / "pins").write_text('{"protocol":"' + pins["protocol_sha256"] + '","coverage":"invalid"}')
            argv = ["evaluate", "--out", root / "report", "--models", root, "--build", root,
                    "--protocol", source / "protocol.json", "--pins", root / "pins", "--matched", root]
            with patch("sys.argv", list(map(str, argv))), patch(
                "apps.agents.finrl_cpu.evaluate.historical",
                side_effect=lambda args, plan, pins, report: report.update(status="synthetic"),
            ):
                main()
            result = load_json((root / "report/result.json").read_text())
            self.assertEqual(result["status"], "synthetic")
            self.assertEqual(result["matched"]["status"], "excluded")

    def test_matched_and_correlated_seeds(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "fixture"
            fixture(source)
            plan = load_json((source / "protocol.json").read_text())
            pins = load_json((source / "pins.json").read_text())
            files = pair(source, (source / "rl.json").read_bytes(), plan, pins)
            for name, raw in files.items():
                (root / name).write_bytes(raw)
            report = matched(root, digest(files["coverage.json"]), plan, {})
            self.assertLess(report["arms"]["finrl-ppo"]["delta_vs_llm"], 0)
            self.assertIsNone(report["costs"]["hypothetical_net_rl_vs_llm_usd"])
            bars, sha = read_bars(root / "bars.csv")
            variants = [["defer"] * len(bars)] * 5
            result = panel(bars, sha, plan["lab"], {key: variants for key in ALGORITHMS})
            self.assertEqual(len(result["tranches"][ALGORITHMS[0]]), 1)
            self.assertEqual(paired([result["tranches"]])["complete_blocks"], 0)
            with self.assertRaisesRegex(ValueError, "missing proposal"):
                panel(bars, sha, plan["lab"], {"broken": [["buy"]]})
