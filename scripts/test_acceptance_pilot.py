"""Synthetic keys and public data only. Independent custody cannot be simulated."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import acceptance_pilot as pilot
from acceptance_freeze import digest, freeze
from acceptance_replay import FIXTURE, pin
from check_pr_evidence import canonical, policy


def prepare(control, package, context):
    (control / "candidate.json").write_text(canonical(context))
    inputs = package / "inputs"
    inputs.write_bytes((FIXTURE / "contract.txt").read_bytes())
    cases = package / "cases.json"
    cases.write_bytes((FIXTURE / "cases.json").read_bytes())
    task = dict(
        repository="ILayZ/QBT",
        issue=376,
        revision=1,
        base_sha=context["base_sha"],
        inputs_sha256=digest(inputs),
        issued_at="2025-01-01T00:00:00Z",
    )
    (control / "task.json").write_text(canonical(task))
    manifest = freeze(task, inputs, cases, "synthetic", "fixture-only", "2025-01-01T00:00:01Z")
    (package / "manifest.json").write_text(canonical(manifest))
    (control / "selection.json").write_text(canonical(dict(manifest_sha256=pin(manifest))))
    keys = {}
    for role, field, second in (("custody", "recorded_at", 2), ("access", "first_access_at", 3)):
        record = dict(source=role, session=manifest["session"], manifest_sha256=pin(manifest))
        record[field] = f"2025-01-01T00:00:0{second}Z"
        path = package / role
        path.write_text(canonical(record))
        key = control / (role + ".key")
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)], check=True)
        keys[role] = Path(str(key) + ".pub").read_text().split()[1]
        subprocess.run(
            ["ssh-keygen", "-Y", "sign", "-f", str(key), "-n", "qbt-" + role + "-v1", str(path)],
            capture_output=True,
            check=True,
        )
        key.unlink()
    (control / "keys.json").write_text(canonical(keys))


class PilotTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.control = root / "supervisor"
        self.package = root / "bundle"
        self.control.mkdir()
        self.package.mkdir()
        self.repo = root / "repo"
        self.repo.mkdir()
        self.args = (self.control, self.package, self.repo)
        self.context = dict(
            repository="ILayZ/QBT", pull_request=1, base_sha="a" * 40, head_sha="b" * 40, tested_sha="c" * 40
        )
        prepare(self.control, self.package, self.context)

    def test_reject_unverified_before_checkout(self):
        for name in ("access.sig", "custody.sig", "cases.json"):
            path = self.package / name
            old = path.read_bytes()
            path.write_bytes(b"altered")
            with self.subTest(name=name), patch.object(pilot, "source") as read, self.assertRaises(ValueError):
                pilot.evaluate(*self.args)
            read.assert_not_called()
            path.write_bytes(old)

    def test_pinned_selection_and_time(self):
        with (
            patch.object(pilot, "now", return_value="2025-01-01T00:00:02Z"),
            self.assertRaisesRegex(ValueError, "future"),
        ):
            pilot.evaluate(*self.args)
        (self.control / "selection.json").write_text(canonical(dict(manifest_sha256="0" * 64)))
        with self.assertRaisesRegex(ValueError, "unselected"):
            pilot.evaluate(*self.args)

    def test_wrong_parent(self):
        with (
            patch.object(pilot.subprocess, "check_output", return_value="a" * 40),
            self.assertRaisesRegex(ValueError, "parents"),
        ):
            pilot.evaluate(*self.args)

    def test_verdict(self):
        for first in ("0.00000001", "invalid"):
            with (
                patch.object(pilot.subprocess, "check_output", return_value="a" * 40 + " " + "b" * 40),
                patch.object(pilot, "source", return_value=b"test"),
                patch.object(pilot, "isolated", return_value=[first, "invalid", "invalid", "invalid"]),
            ):
                report = pilot.evaluate(*self.args)
            self.assertEqual(report["failures"], int(first == "invalid"))
            self.assertFalse(report["independent"])
            self.assertTrue(report["signatures_verified"])
            self.assertNotIn("fixture-only", canonical(report))
            self.assertNotIn("0.00000001", canonical(report))
        self.assertEqual(policy(["scripts/acceptance_pilot.py"])[0], "high")


def hosted_smoke():
    context = dict(
        repository="ILayZ/QBT",
        pull_request=int(os.environ["PR_NUMBER"]),
        base_sha=os.environ["BASE"],
        head_sha=os.environ["PR_HEAD"],
        tested_sha=os.environ["GITHUB_SHA"],
    )
    with tempfile.TemporaryDirectory() as directory:
        control = Path(directory) / "control"
        package = Path(directory) / "public"
        control.mkdir()
        package.mkdir()
        prepare(control, package, context)
        command = [sys.executable, str(Path(pilot.__file__)), str(control), str(package), "candidate"]
        report = json.loads(subprocess.check_output(command, timeout=60))
        if (
            report["verdict"] != "passed"
            or report["independent"] is not False
            or report["signatures_verified"] is not True
            or report["cases"] != 4
            or any(report[key] != value for key, value in context.items())
        ):
            raise RuntimeError("unexpected rehearsal report")
        (package / "access.sig").write_bytes(b"altered")
        invalid = subprocess.run(command, capture_output=True, timeout=30)
        if invalid.returncode != 2 or invalid.stdout:
            raise RuntimeError("signature rejection control failed")
        print(canonical(report))


if __name__ == "__main__":
    hosted_smoke()
