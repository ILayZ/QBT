import copy
import json
import unittest

from run import ROOT, compare_reference, deployment_image

from check_pr_evidence import policy


class HistoryTests(unittest.TestCase):
    def test_high_tier(self):
        for path in ROOT.iterdir():
            if path.is_file():
                self.assertEqual(policy(["verification/acceptance/history/" + path.name])[0], "high")

    def test_image(self):
        image = "python:3.15-slim@sha256:" + "a" * 64
        self.assertEqual(
            deployment_image(f"# syntax=docker/dockerfile:1\n\nFROM --platform=linux/amd64 {image} AS run"), image
        )
        with self.assertRaisesRegex(ValueError, "multi-stage"):
            deployment_image(f"FROM {image}\nFROM {image}")
        for invalid in ("", "FROM", "FROM python:latest", "FROM python:3@sha256:abc"):
            with self.assertRaises(ValueError):
                deployment_image(invalid)

    def test_runtime_fields_can_differ(self):
        reference = json.loads((ROOT / "local.json").read_text())
        actual = copy.deepcopy(reference)
        actual.update(image="other", host_python="3.15", wall_ns=1)
        actual["cases"][0]["after"].update(python="3.15", elapsed_ns=100)
        compare_reference(actual, reference)

    def test_changed_evidence_rejected(self):
        reference = json.loads((ROOT / "local.json").read_text())
        for field in ("runner_sha256", "probe_sha256"):
            with self.assertRaises(ValueError):
                compare_reference(reference | {field: "0" * 64}, reference)
        for stage in ("baseline", "before", "after"):
            actual = copy.deepcopy(reference)
            actual["cases"][0][stage]["value"] = "changed"
            with self.assertRaises(ValueError):
                compare_reference(actual, reference)
