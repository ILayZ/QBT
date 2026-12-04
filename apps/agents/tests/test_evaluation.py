import copy
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from apps.agents.evaluation import Baseline, Candidate, evaluate, verify_report
from apps.agents.paper import InvalidInput, Settings, hash_bytes, json_bytes, read_bars

ROOT = Path(__file__).resolve().parents[3]
BARS = ROOT / "apps/agents/examples/bars.csv"
HOLD = {"action": "hold"}


def target(weight):
    return {"action": "target_weight", "weight": weight}


class CapturedPolicy:
    def __init__(self, proposals):
        self.proposals = proposals
        self.market_seen = []

    def propose(self, snapshot):
        self.market_seen.append(snapshot.closed_bar)
        return self.proposals[snapshot.bar_index]


class OfflineEvaluationTests(unittest.TestCase):
    def setUp(self):
        self.bars, self.digest = read_bars(BARS)
        self.settings = Settings.from_values("BTC-USD", "1000", "0.5")
        self.baseline = Baseline.from_value({"quote_per_interval": "100", "every_bars": 2})
        self.proposals_a = [target("0.5"), target("0.9"), target("0"), HOLD, target("0.25")]
        self.proposals_b = [HOLD] * len(self.bars)
        self.a = CapturedPolicy(self.proposals_a)
        self.b = CapturedPolicy(self.proposals_b)
        self.candidates = (
            Candidate("alpha", "local-stub", "alpha-v1", "fixture-01", self.a,
                      {"amount_usd": "0.014", "source": "fixture_estimate"}),
            Candidate("beta", "local-stub", "beta-v2", "fixture-02", self.b),
        )

    def run_report(self):
        return evaluate(self.bars, self.digest, self.settings, self.baseline, self.candidates)

    def test_comparison_metrics_provenance_and_independent_common_market_inputs(self):
        data = json.loads(self.run_report())
        self.assertEqual(self.a.market_seen, self.b.market_seen)
        self.assertEqual(self.a.market_seen, self.bars)
        self.assertEqual(data["dataset"]["sha256"], self.digest)
        self.assertTrue(data["execution"]["independent_accounts"])
        baseline, alpha, beta = data["participants"]
        journal = [json.loads(line) for line in baseline["journal_jsonl"].splitlines()]
        self.assertEqual([x["bar"] for x in journal if x["event"] == "paper_fill"], [1, 3])
        self.assertEqual(next(x["proposal"] for x in journal if x["event"] == "proposal"), target("0.1"))
        self.assertEqual(alpha["cost"]["amount_usd"], "0.014")
        self.assertEqual(alpha["cost"]["source"], "fixture_estimate")
        self.assertIsNone(beta["cost"]["amount_usd"])
        self.assertEqual(beta["cost"]["status"], "unavailable")
        self.assertEqual(baseline["cost"]["status"], "not_applicable")
        self.assertEqual(alpha["metrics"]["risk_outcomes"], {"allow": 3, "hold": 1, "reject": 1})
        self.assertEqual(alpha["metrics"]["risk_rejection_rate"], "0.2")
        self.assertEqual(alpha["metrics"]["max_drawdown"], "0.30769231")
        self.assertEqual(alpha["metrics"]["turnover_over_initial_cash"], "0.9")
        self.assertEqual(alpha["metrics"]["gross_traded_quote"], "900")
        self.assertEqual(alpha["metrics"]["final_equity"], "900")
        self.assertEqual(beta["metrics"]["final_equity"], "1000")
        self.assertEqual(beta["metrics"]["fills"], 0)
        self.assertEqual(data["pairwise_comparison"][-1], {
            "left": "alpha", "right": "beta", "compared_bars": 5, "different_proposals": 4,
        })
        self.assertEqual(data["differences"][0]["timestamp"], self.bars[0].time)
        self.assertEqual(alpha["journal_sha256"], hash_bytes(alpha["journal_jsonl"].encode("ascii")))

    def test_report_replays_without_any_policy_and_rejects_tampering(self):
        report = self.run_report()
        with (
            patch("apps.agents.evaluation.run_paper", side_effect=AssertionError("policy invoked")),
            patch.object(CapturedPolicy, "propose", side_effect=AssertionError("called external policy")),
        ):
            self.assertEqual(verify_report(self.bars, self.digest, report), report)
        raw = json.loads(report)
        edits = {
            "wrong_schedule": lambda r: r["participants"][0]["identity"].update(quote_per_interval="400"),
            "wrong_metrics": lambda r: r["participants"][1]["metrics"].update(final_equity="1000"),
            "wrong_hash": lambda r: r["participants"][1].update(journal_sha256="0" * 64),
            "different_settings": lambda r: r["settings"].update(initial_cash="20"),
            "wrong_version": lambda r: r.update(schema_version=True),
        }
        for title, edit in edits.items():
            with self.subTest(title=title):
                bad = copy.deepcopy(raw)
                edit(bad)
                with self.assertRaises(InvalidInput):
                    verify_report(self.bars, self.digest, json_bytes(bad) + b"\n")
        with self.assertRaisesRegex(InvalidInput, "dataset"):
            verify_report(self.bars, "0" * 64, report)

    def test_cli_round_trip_and_validation(self):
        config = {
            "version": 1,
            "symbol": "BTC-USD",
            "initial_cash": "1000",
            "max_weight": "0.5",
            "baseline": {"quote_per_interval": "100", "every_bars": 2},
            "models": [
                {"id": c.id, "provider": c.provider, "model": c.model, "revision": c.revision,
                 "proposals": c.policy.proposals, "cost": c.cost}
                for c in self.candidates
            ],
        }
        base = [sys.executable, "-m", "apps.agents.evaluation"]
        with tempfile.TemporaryDirectory() as tmp:
            spec = Path(tmp) / "spec.json"
            report = Path(tmp) / "report.json"
            spec.write_text(json.dumps(config), encoding="utf-8")
            cmd = base + ["run", "--bars", str(BARS), "--spec", str(spec)]
            result = subprocess.run(cmd, cwd=ROOT, capture_output=True, check=True)
            self.assertEqual(subprocess.check_output(cmd, cwd=ROOT), result.stdout)
            report.write_bytes(result.stdout)
            self.assertEqual(
                subprocess.check_output(base + ["replay", "--bars", str(BARS), "--report", str(report)], cwd=ROOT),
                result.stdout,
            )
            config["models"][0]["model"] = "alpha-latest"
            spec.write_text(json.dumps(config), encoding="utf-8")
            failure = subprocess.run(cmd, cwd=ROOT, capture_output=True, check=False)
            self.assertEqual(failure.returncode, 2)
            self.assertFalse(failure.stdout)
            self.assertIn(b"immutable version", failure.stderr)


if __name__ == "__main__":
    unittest.main()
