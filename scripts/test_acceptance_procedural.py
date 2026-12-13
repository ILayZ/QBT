import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import acceptance_procedural as pilot
from acceptance_freeze import digest, freeze
from check_pr_evidence import canonical, policy


class ProceduralTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.package = self.root / "package"
        self.supervisor = self.root / "supervisor"
        self.package.mkdir()
        self.supervisor.mkdir()
        inputs = self.package / "inputs"
        inputs.write_bytes(b"synthetic contract")
        cases = self.package / "cases.json"
        cases.write_text(canonical([dict(value="2", expected="2"), dict(value="x", expected="invalid")]))
        task = dict(
            repository="ILayZ/QBT",
            issue=376,
            revision=2026121301,
            base_sha=pilot.BASE,
            issued_at="2025-01-01T00:00:00Z",
            inputs_sha256=digest(inputs),
        )
        manifest = freeze(task, inputs, cases, "synthetic", "fixture", "2025-01-01T00:00:01Z")
        (self.supervisor / "task.json").write_text(canonical(task))
        (self.supervisor / "selection.json").write_text(canonical(dict(manifest_sha256=pilot.pin(manifest))))
        (self.package / "manifest.json").write_text(canonical(manifest))

    def test_exact_frozen_inputs(self):
        cases, _ = pilot.private_cases(self.root)
        self.assertEqual(len(cases), 2)
        for path in (self.package / "inputs", self.package / "cases.json", self.supervisor / "selection.json"):
            original = path.read_bytes()
            path.write_bytes(b"{}")
            with self.subTest(path=path), self.assertRaises(ValueError):
                pilot.private_cases(self.root)
            path.write_bytes(original)

    def test_private_mode_refuses_actions(self):
        with patch.dict(os.environ, GITHUB_ACTIONS="true"), self.assertRaisesRegex(ValueError, "offline"):
            pilot.private_report(self.root, "0" * 64)

    def test_divergent_baseline_rejected_before_cases(self):
        with (
            patch.dict(os.environ, clear=True),
            patch.object(pilot, "baseline", return_value={}),
            patch.object(pilot, "private_cases") as read,
            self.assertRaisesRegex(ValueError, "baseline mismatch"),
        ):
            pilot.private_report(self.root, "0" * 64)
        read.assert_not_called()

    def test_unreviewed_module_rejected(self):
        with self.assertRaisesRegex(ValueError, "unreviewed"):
            pilot.variants(b"other")

    def test_review_tier(self):
        for path in ("scripts/acceptance_procedural.py", "scripts/test_acceptance_procedural.py"):
            self.assertEqual(policy([path])[0], "high")
