import json
import os
import subprocess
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
        self.head = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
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
            pilot.private_report(self.root, "0" * 64, 1, 1, self.head)

    def test_divergent_baseline_rejected_before_cases(self):
        with (
            patch.dict(os.environ, clear=True),
            patch.object(pilot, "baseline", return_value={}),
            patch.object(pilot, "private_cases") as read,
            self.assertRaisesRegex(ValueError, "baseline mismatch"),
        ):
            pilot.private_report(self.root, "0" * 64, 1, 1, self.head)
        read.assert_not_called()

    def test_unreviewed_module_rejected(self):
        with self.assertRaisesRegex(ValueError, "unreviewed"):
            pilot.variants(b"other")

    def test_review_tier(self):
        for path in ("scripts/acceptance_procedural.py", "scripts/test_acceptance_procedural.py"):
            self.assertEqual(policy([path])[0], "high")

    def replace_cases(self, values):
        path = self.package / "cases.json"
        path.write_text(canonical(values))
        manifest = self.package / "manifest.json"
        record = json.loads(manifest.read_text())
        record["bundle_sha256"] = digest(path)
        manifest.write_text(canonical(record))
        (self.supervisor / "selection.json").write_text(canonical({"manifest_sha256": pilot.pin(record)}))

    def test_bad_metadata(self):
        for path, change in (
            (self.supervisor / "task.json", dict(revision=1)),
            (self.package / "manifest.json", dict(model="changed")),
            (self.package / "manifest.json", dict(frozen_at="2024-01-01T00:00:00Z")),
        ):
            old = path.read_text()
            path.write_text(canonical(json.loads(old) | change))
            with self.assertRaises(ValueError):
                pilot.private_cases(self.root)
            path.write_text(old)

    def test_bad_controls(self):
        good = dict(value="1", expected="1")
        for cases in ([good, good], [good], [dict(value="x", expected="invalid")]):
            self.replace_cases(cases)
            with self.assertRaises(ValueError):
                pilot.private_cases(self.root)

    def test_private_flags_and_overlap(self):
        module = b"fixture"
        baseline = dict(
            runtime={},
            timings_ns={"original": {}},
            rows=[dict(name="original", module_sha256=pilot.sha(module), errors={})],
        )
        with (
            patch.dict(os.environ, clear=True),
            patch.object(pilot, "baseline", return_value=baseline),
            patch.object(pilot, "snapshot", return_value={"original": module}),
            patch.object(pilot, "score", return_value=0),
            patch.object(pilot, "PARSER", "paper.py"),
        ):
            result = pilot.private_report(self.root, pilot.baseline_pin(baseline), 1, 1, self.head)
            for key in ("independent", "signatures_verified", "chronology_verified", "designer_isolation_verified"):
                self.assertIs(result[key], False)
        self.replace_cases(pilot.load_cases(pilot.PUBLIC))
        with (
            patch.dict(os.environ, clear=True),
            patch.object(pilot, "baseline", return_value=baseline),
            self.assertRaisesRegex(ValueError, "no additional"),
        ):
            pilot.private_report(self.root, pilot.baseline_pin(baseline), 1, 1, self.head)

    def test_runtime_and_timing_pin(self):
        a = dict(runtime="3.12.16", timings_ns={"unit": 1})
        self.assertEqual(pilot.baseline_pin(a), pilot.baseline_pin(a | dict(timings_ns={})))
        self.assertNotEqual(pilot.baseline_pin(a), pilot.baseline_pin(a | dict(runtime="3.12.15")))
        with patch.object(pilot.sys, "version_info", (3, 11)), self.assertRaises(ValueError):
            pilot.runtime()

    def test_mutant_crash_and_timeout(self):
        for error, reason in (
            (subprocess.CalledProcessError(2, "unit"), "probe_error"),
            (subprocess.TimeoutExpired("probe", 1), "timeout"),
        ):

            def fault(exc=error):
                raise exc

            times, errors = {}, {}
            self.assertIsNone(pilot.measure(fault, "mutant", "unit", times, errors))
            self.assertEqual(errors["unit"], reason)
            self.assertIn("unit", times)
            with self.assertRaises(ValueError):
                pilot.measure(fault, "original", "unit", times, errors)

    def test_exact_panel(self):
        if (
            not os.environ.get("QBT_TEST_PINNED_HISTORY")
            and subprocess.run(["git", "cat-file", "-e", pilot.BASE], capture_output=True).returncode
        ):
            self.skipTest("Full history exercised by procedural workflow")
        with tempfile.TemporaryDirectory() as tmp:
            panel = pilot.snapshot(Path(tmp))
        self.assertEqual(
            list(panel),
            [
                "original",
                "range-0-0-+1",
                "range-0-1--1",
                "range-0-1-+1",
                "range-1-0--1",
                "range-1-0-+1",
                "range-1-1--1",
                "range-1-1-+1",
                "zero-control",
            ],
        )
