"""Offline regression and tamper checks for the pinned synthetic RL report."""

import copy
import runpy
import tempfile
import unittest
from pathlib import Path

from apps.agents.lab_prereg import canonical
from apps.agents.lab_rl_data import build
from apps.agents.lab_rl_protocol import protocol_digest
from apps.agents.lab_rl_report import EXAMPLES, FIXTURE, generate, replay, verify_trials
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


if __name__ == "__main__":
    unittest.main()
