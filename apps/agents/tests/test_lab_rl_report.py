"""Offline regression and tamper checks for the pinned synthetic RL report."""

import copy
import runpy
import shutil
import tempfile
import unittest
from pathlib import Path

from apps.agents import lab_rl_data
from apps.agents.finrl_cpu.train import select
from apps.agents.lab_prereg import canonical, digest
from apps.agents.lab_rl_data import build
from apps.agents.lab_rl_protocol import protocol_digest
from apps.agents.lab_rl_report import EXAMPLES, FIXTURE, generate, generate_historical, replay, verify_trials
from apps.agents.paper import load_json


class ReportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tmp.name)
        demo = cls.root / "demo"
        runpy.run_path(str(EXAMPLES / "make_rl_history.py"))["generate"](demo)
        cls.plan = load_json((demo / "plan.json").read_text())
        cls.plan["search"]["steps_per_trial"] = 32
        cls.manifest = build((demo / "bars.csv").read_bytes(), load_json((demo / "source.json").read_text()),
                             cls.root / "build", cls.plan, protocol_digest(cls.plan))
        cls.fixture = load_json(FIXTURE.read_text())

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_canonical_outputs(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "report"
            generate(out)
            for name in ("protocol.json", "manifest.json", "report.json"):
                self.assertEqual((out / name).read_bytes(), (EXAMPLES / "rl-report" / name).read_bytes())
        self.assertEqual(replay(self.fixture, self.plan, self.manifest, self.root / "build"),
                         self.fixture["aggregate"])

    def test_changed_fixture_and_policy_hash_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            changed = copy.deepcopy(self.fixture)
            changed["attempts"][0][0]["curve"][0]["policy_sha256"] = "0" * 64
            (root / "changed.json").write_bytes(canonical(changed))
            with self.assertRaisesRegex(ValueError, "fixture digest mismatch"):
                generate(root / "out", root / "changed.json")
            changed["attempts"][0][0]["curve"][0]["policy_sha256"] = "invalid"
            with self.assertRaisesRegex(ValueError, "invalid policy hash"):
                verify_trials(changed["attempts"][0], changed["selections"][0], self.plan)

    def test_swapped_folds_and_selections_rejected(self):
        changed = copy.deepcopy(self.fixture)
        changed["folds"].reverse()
        with self.assertRaisesRegex(ValueError, "fold identity"):
            replay(changed, self.plan, self.manifest, self.root / "build")
        changed = copy.deepcopy(self.fixture)
        changed["selections"][0]["finrl-ppo"] = -1
        with self.assertRaisesRegex(ValueError, "selection mismatch"):
            replay(changed, self.plan, self.manifest, self.root / "build")

    def test_changed_dataset_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "fold-0" / "test"
            target.mkdir(parents=True)
            data = (self.root / "build/fold-0/test/bars.csv").read_bytes()
            (target / "bars.csv").write_bytes(data.replace(b"10000", b"10001", 1))
            with self.assertRaisesRegex(ValueError, "fold bars mismatch"):
                replay(self.fixture, self.plan, self.manifest, root)


    def historical_bundle(self, root, *, valuation_hour=None):
        # Exercise the historical input contract entirely with invented data and frozen proposals.
        build_dir = root / "build"
        shutil.copytree(self.root / "build", build_dir)
        manifest = copy.deepcopy(self.manifest)
        manifest["provenance"]["source"]["venue"] = "mock-historical"
        plan = copy.deepcopy(self.plan)
        if valuation_hour is not None:
            markers = build_dir / "valuation-only.json"
            markers.write_bytes(canonical([valuation_hour]))
            marker_sha = digest(markers.read_bytes())
            plan.update(version="qbt-lab-rl-v2", valuation_only_sha256=marker_sha)
            manifest.update(version="qbt-lab-rl-data-v2", protocol_sha256=digest(canonical(plan)))
            manifest["provenance"]["valuation_only_sha256"] = marker_sha
        manifest_path = build_dir / "manifest.json"
        manifest_path.write_bytes(canonical(manifest))
        score = copy.deepcopy(self.fixture)
        score.update(status="historical", matched={"status": "unavailable"})
        score["inputs"] = {
            "manifest": digest(manifest_path.read_bytes()), "protocol": digest(canonical(plan)), "ledgers": []
        }
        models = root / "models"
        for i, fold in enumerate(manifest["folds"]):
            trials = score["attempts"][i]
            ledger = {
                "status": "passed", "mode": "research",
                "manifest_sha256": score["inputs"]["manifest"],
                "fit": fold["fit"], "train": fold["train"], "trials": trials,
                "validation": {
                    "fold": i, "protocol_sha256": score["inputs"]["protocol"], "split": "validation",
                    **{k: fold["validation"][k] for k in ("bars_sha256", "features_sha256")},
                },
                "selection": {
                    name: select([t for t in trials if t["algorithm"] == name])
                    for name in score["selections"][i]
                },
            }
            ledger_path = models / f"fold-{i}" / "ledger.json"
            ledger_path.parent.mkdir(parents=True)
            ledger_path.write_bytes(canonical(ledger))
            score["inputs"]["ledgers"].append(digest(ledger_path.read_bytes()))
        plan_path = root / "protocol.json"
        plan_path.write_bytes(canonical(plan))
        score_path = root / "result.json"
        score_path.write_bytes(canonical(score))
        args = (score_path, digest(score_path.read_bytes()), plan_path, build_dir, models)
        return score, args

    def test_historical_ingest_with_mock_provenance(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            score, args = self.historical_bundle(root)
            score_path = args[0]
            out = root / "report"
            generate_historical(out, *args)
            report = load_json((out / "report.json").read_text())
            self.assertEqual(report["evidence"]["historical"], "replayed")
            self.assertEqual(report["decision"]["exceeded"], [])
            self.assertEqual(report["decision"]["llm_comparison"], "inconclusive")
            self.assertEqual(report["aggregate"], score["aggregate"])
            trial = score["attempts"][0][0]
            trial["curve"][0]["policy_sha256"] = "0" * 64
            score_path.write_bytes(canonical(score))
            with self.assertRaisesRegex(ValueError, "digest mismatch: result.json"):
                generate_historical(root / "failed", *args)
            with self.assertRaisesRegex(ValueError, "ledger attempts mismatch"):
                generate_historical(root / "failed", score_path, digest(score_path.read_bytes()), *args[2:])
            score_path.write_bytes(canonical(self.fixture))
            with self.assertRaisesRegex(ValueError, "expected completed historical evaluation"):
                generate_historical(root / "failed", score_path, digest(score_path.read_bytes()), *args[2:])
            self.assertFalse((root / "failed").exists())

    def test_guarded_historical_ingest_checks_valuation_only_sidecar(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, args = self.historical_bundle(root, valuation_hour="2024-01-11T12:00:00Z")
            if not hasattr(lab_rl_data, "load_valuation_only"):
                with self.assertRaisesRegex(ValueError, "v2 evaluator required"):
                    generate_historical(root / "failed", *args)
                self.assertFalse((root / "failed").exists())
                return
            generate_historical(root / "report", *args)
            report = load_json((root / "report" / "report.json").read_text())
            markers = args[3] / "valuation-only.json"
            self.assertEqual(report["sources"]["valuation_only"], digest(markers.read_bytes()))
            markers.write_bytes(canonical(["2024-01-11T00:00:00Z"]))
            with self.assertRaisesRegex(ValueError, "valuation-only digest mismatch"):
                generate_historical(root / "failed", *args)
            self.assertFalse((root / "failed").exists())

    def test_guarded_historical_ingest_rejects_contribution_on_pinned_valuation_hour(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, args = self.historical_bundle(root, valuation_hour="2024-01-11T00:00:00Z")
            expected = ("overlaps a valuation-only hour" if hasattr(lab_rl_data, "load_valuation_only")
                        else "v2 evaluator required")
            with self.assertRaisesRegex(ValueError, expected):
                generate_historical(root / "failed", *args)
            self.assertFalse((root / "failed").exists())


if __name__ == "__main__":
    unittest.main()
