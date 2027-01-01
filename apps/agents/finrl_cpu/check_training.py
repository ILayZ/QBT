"""Opt-in CPU training tests. Set FINRL_ARCHIVE to the pinned source tarball."""

import json
import os
import runpy
import subprocess
import sys
import unittest
from argparse import Namespace
from pathlib import Path
from tempfile import TemporaryDirectory

from apps.agents.lab_prereg import file_digest
from apps.agents.lab_rl_data import build

from .train import DEMO, inputs, select

GENERATOR = Path(__file__).resolve().parents[1] / "examples/agent-lab/make_rl_history.py"


class TrainingTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        demo, target = self.root / "demo", self.root / "build"
        runpy.run_path(str(GENERATOR))["generate"](demo)
        plan = json.loads((demo / "plan.json").read_text())
        build((demo / "bars.csv").read_bytes(), json.loads((demo / "source.json").read_text()), target, plan, DEMO)
        self.args = Namespace(
            build=target, protocol=demo / "plan.json", protocol_sha256=DEMO, fold=0,
            manifest_sha256=file_digest(target / "manifest.json"), smoke=True,
        )

    def test_hash_and_split_rejection(self):
        target = self.args.build / "fold-0"
        self.args.manifest_sha256 = "0" * 64
        with self.assertRaisesRegex(ValueError, "digest mismatch"):
            inputs(self.args, self.root)
        self.args.manifest_sha256 = file_digest(self.args.build / "manifest.json")
        (target / "train").rename(target / "real-train")
        (target / "train").symlink_to(target / "test")
        with self.assertRaisesRegex(ValueError, "boundaries"):
            inputs(self.args, self.root)
        (target / "train").unlink()
        (target / "test").rename(target / "train")
        with self.assertRaisesRegex(ValueError, "digest mismatch"):
            inputs(self.args, self.root)

    def test_selection_and_failure(self):
        def trial(a, b):
            return {"status": "passed", "curve": [
                {"step": 16, "validation_btc_per_usd": a}, {"step": 32, "validation_btc_per_usd": b},
            ]}

        trials = [trial("1/10", "0"), trial("0", "1/10")]
        self.assertEqual(select(trials), {"step": 16, "mean_validation_btc_per_usd": "1/20"})
        self.assertEqual(select([*trials, trial("0", "1/10")])["step"], 32)
        self.assertIsNone(select([*trials, {"status": "failed"}]))

    def test_reset_and_mutation_guard(self):
        import numpy as np
        import torch

        from .training_backend import TrainingCycle, validate

        _, _, _, train, validation = inputs(self.args, self.root)
        cycle = TrainingCycle([train[0], validation])
        self.assertEqual(cycle.reset()[1]["bar"], 0)
        self.assertEqual(cycle.reset()[1]["bar"], 0)
        self.assertEqual(cycle.index, 1)

        class MutatesBuffer:
            policy = torch.nn.BatchNorm1d(1)

            def predict(self, obs, deterministic):
                self.policy.running_mean.add_(1)
                return np.array(1), None

        with self.assertRaisesRegex(RuntimeError, "changed policy"):
            validate(MutatesBuffer(), validation)

    def test_all_backends_without_test_files(self):
        (self.args.build / "fold-0/test").rename(self.root / "withheld")
        out = self.root / "run"
        subprocess.run([
            sys.executable, "-m", "apps.agents.finrl_cpu.train", "--smoke",
            "--archive", os.environ["FINRL_ARCHIVE"], "--protocol", self.args.protocol,
            "--protocol-sha256", DEMO, "--build", self.args.build,
            "--manifest-sha256", self.args.manifest_sha256, "--fold", "0", "--seconds", "180", "--out", out,
        ], check=True, timeout=200)
        report = json.loads((out / "ledger.json").read_text())
        self.assertEqual(report["status"], "passed")
        self.assertEqual(len(report["trials"]), 3)
        for t in report["trials"]:
            self.assertEqual([p["step"] for p in t["curve"]], [16, 32])
            for point in t["curve"]:
                folder = out / t["algorithm"] / str(t["seed"]) / str(point["step"])
                self.assertEqual(point["checkpoint_sha256"], file_digest(folder / "policy.zip"))
                self.assertEqual(point["proposals_sha256"], file_digest(folder / "proposals.json"))
                export = json.loads((folder / "proposals.json").read_text())
                self.assertEqual(export["split"], "validation")
                self.assertEqual([r["applied_bar"] for r in export["rows"]], [*range(1, 24), None])
