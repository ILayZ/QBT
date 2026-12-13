"""Synthetic keys and public data only. Independent custody cannot be simulated."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import acceptance_pilot as pilot
from acceptance_freeze import digest, freeze
from acceptance_replay import FIXTURE, pin
from check_pr_evidence import canonical, policy, strict_load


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


ANSWERS = [case["expected"] for case in strict_load(FIXTURE / "cases.json")]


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
        self.enterContext(patch.object(pilot, "require_image"))

    def test_reject_unverified_before_checkout(self):
        for name in ("access.sig", "custody.sig", "cases.json", "manifest.json", "inputs", "custody", "access"):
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
                patch.object(pilot, "merge_tree", return_value="d" * 40),
                patch.object(pilot, "source", return_value=b"test"),
                patch.object(pilot, "isolated", return_value=["1.25", first, *ANSWERS[1:]]),
            ):
                report = pilot.evaluate(*self.args)
            self.assertEqual(report["failures"], int(first == "invalid"))
            self.assertFalse(report["independent"])
            self.assertTrue(report["signatures_verified"])
            self.assertNotIn("fixture-only", canonical(report))
            self.assertNotIn("0.00000001", canonical(report))
        self.assertEqual(policy(["scripts/acceptance_pilot.py"])[0], "high")

    def test_same_source_or_signer(self):
        for path, field, reason in (
            (self.package / "access", "source", "same source"),
            (self.control / "keys.json", "access", "same signer"),
        ):
            original = path.read_text()
            value = json.loads(original)
            value[field] = value.get("custody", "custody")
            path.write_text(canonical(value))
            with self.assertRaisesRegex(ValueError, reason):
                pilot.evaluate(*self.args)
            path.write_text(original)

    def test_merge_content(self):
        def git(*args):
            return subprocess.check_output(
                ["git", "-C", str(self.repo), "-c", "user.name=Fixture", "-c", "user.email=test@example.org", *args],
                text=True,
            ).strip()

        git("init", "-q")
        git("commit", "--allow-empty", "-qm", "base")
        base = git("rev-parse", "HEAD")
        (self.repo / "paper.py").write_text("original")
        git("add", "paper.py")
        git("commit", "-qm", "head")
        head = git("rev-parse", "HEAD")
        for rev in (head, base):
            tree = git("rev-parse", rev + "^{tree}")
            merge = git("commit-tree", tree, "-p", base, "-p", head, "-m", "merge")
            if rev == head:
                self.assertEqual(pilot.merge_tree(self.repo, base, head, merge), tree)
            else:
                with self.assertRaisesRegex(ValueError, "tree mismatch"):
                    pilot.merge_tree(self.repo, base, head, merge)

    def test_staging(self):
        for name in ("keys.json", "candidate.json", "selection.json", "task.json"):
            path = self.control / name
            original = path.rename(path.with_suffix(".saved"))
            path.symlink_to(original)
            with self.assertRaises(OSError):
                pilot.evaluate(*self.args)
            path.unlink()
            original.rename(path)
        path = self.package / "inputs"
        path.write_bytes(b"x" * 65537)
        with self.assertRaises(ValueError):
            pilot.evaluate(*self.args)
        path.unlink()
        os.mkfifo(path)
        with self.assertRaises(ValueError):
            pilot.evaluate(*self.args)

    def test_invalid_module_exit(self):
        with (
            patch.object(pilot, "merge_tree", return_value="e" * 40),
            patch.object(pilot, "source", side_effect=pilot.InvalidModule()),
            patch.object(pilot, "isolated") as probe,
            patch.object(sys, "argv", ["cli", *map(str, self.args)]),
            redirect_stdout(StringIO()) as out,
        ):
            self.assertEqual(pilot.main(), 1)
            report = json.loads(out.getvalue())
            self.assertEqual(report["reason"], "invalid_module")
            self.assertIsNone(report["failures"])
            probe.assert_not_called()

    def test_invalid_only(self):
        with patch.object(pilot, "isolated", return_value=["invalid", "invalid"]):
            self.assertEqual(pilot.compare(b"test", ["-1"], [{"expected": "invalid"}]), (None, "positive_control"))

    def test_cli(self):
        for outcome, code, reason in [
            (["1.25", *ANSWERS], 0, None),
            (["1.25", "invalid", *ANSWERS[1:]], 1, "mismatch"),
            (["invalid"] * (len(ANSWERS) + 1), 1, "positive_control"),
            ([], 1, "malformed_output"),
            (ValueError("probe failed"), 1, "crash"),
            (ValueError("probe timeout"), 1, "timeout"),
            (ValueError("excess output"), 1, "malformed_output"),
            (UnicodeDecodeError("ascii", bytes([255]), 0, 1, "invalid"), 1, "malformed_output"),
            (subprocess.TimeoutExpired("docker", 12), 1, "timeout"),
            (FileNotFoundError("docker"), 2, None),
            (AttributeError("sensitive"), 2, None),
        ]:
            with (
                self.subTest(outcome=outcome),
                patch.object(pilot, "merge_tree", return_value="e" * 40),
                patch.object(pilot, "source", return_value=b"test"),
                patch.object(pilot, "isolated", side_effect=[outcome]),
                patch.object(sys, "argv", ["cli", *map(str, self.args)]),
                redirect_stdout(StringIO()) as out,
                redirect_stderr(StringIO()) as err,
            ):
                if code == 2:
                    with self.assertRaises(SystemExit) as stop:
                        pilot.main()
                    self.assertEqual(stop.exception.code, 2)
                    self.assertEqual(out.getvalue(), "")
                    self.assertNotIn("sensitive", err.getvalue())
                else:
                    self.assertEqual(pilot.main(), code)
                    report = json.loads(out.getvalue())
                    self.assertEqual(report["reason"], reason)
                    self.assertEqual(report["verdict"], "failed" if code else "passed")
                    keys = report["key_fingerprints"]
                    self.assertNotEqual(keys["custody"], keys["access"])
                    expected = subprocess.check_output(
                        ["ssh-keygen", "-lf", str(self.control / "access.key.pub")], text=True
                    )
                    self.assertEqual(keys["access"], expected.split()[1])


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
        command = [sys.executable, str(Path(pilot.__file__)), str(control), str(package), "."]
        report = json.loads(subprocess.check_output(command, timeout=60))
        if (
            report["verdict"] != "passed"
            or report["independent"] is not False
            or report["signatures_verified"] is not True
            or report["cases"] != len(ANSWERS)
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
