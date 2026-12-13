import os
import tempfile
import unittest
from contextlib import chdir, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import acceptance_replay as runner
from check_pr_evidence import policy, strict_load


class ReplayTests(unittest.TestCase):
    def setUp(self):
        self.base = "a" * 40
        with patch.object(runner, "now", return_value="2026-12-13T01:00:00Z"):
            self.record = runner.register(self.base, 42, 1)
        self.args = [self.record, runner.pin(self.record), self.base, 42, 1, "2026-12-13T01:00:01Z"]

    def test_bound_registration(self):
        self.assertEqual(runner.validate(*self.args), strict_load(runner.FIXTURE / "cases.json"))
        self.assertEqual(policy(["scripts/acceptance_replay.py"])[0], "high")
        for index, wrong in [(1, "f" * 64), (2, "b" * 40), (3, 43), (4, 2), (5, self.record["recorded_at"])]:
            args = self.args.copy()
            args[index] = wrong
            with self.subTest(index=index), self.assertRaises(ValueError):
                runner.validate(*args)

    def test_wrong_checkout(self):
        with patch.object(runner.subprocess, "check_output", return_value="b" * 40), self.assertRaises(ValueError):
            runner.source(".", self.base)

    def test_no_empty_or_inapplicable_control(self):
        with self.assertRaises(ValueError):
            runner.replay(b"", [])
        with self.assertRaises(ValueError):
            runner.replay(b"", runner.validate(*self.args))

    def test_failed_baseline_and_probe_errors_propagate(self):
        for result in (["invalid"], RuntimeError("probe failed")):
            with patch.object(runner, "isolated", side_effect=[result]), self.assertRaises((ValueError, RuntimeError)):
                runner.replay(b"if positive and number == ZERO:", runner.validate(*self.args))

    def test_mismatch_scored_outside_probe(self):
        cases = runner.validate(*self.args)
        clean = ["1.25", *[case["expected"] for case in cases]]
        mutant = clean.copy()
        mutant[2] = "0.00000000"
        with patch.object(runner, "isolated", side_effect=[clean, mutant]):
            self.assertEqual(runner.replay(b"if positive and number == ZERO:", cases), {"candidate": [], "seeded": [1]})

    def test_control_policy(self):
        for path in (
            "verification/acceptance/cases.json",
            "verification/acceptance/contract.txt",
            "scripts/test_acceptance_replay.py",
        ):
            self.assertEqual(policy([path])[0], "high")

    def test_source_size(self):
        for entry in (
            "",
            "040000 tree abc - path",
            "160000 commit abc - path",
            "120000 blob abc 4 path",
            "100644 blob abc 0 path",
            "100644 blob abc 524289 path",
        ):
            with (
                patch.object(runner.subprocess, "check_output", side_effect=[self.base, entry]),
                self.assertRaises(runner.InvalidModule),
            ):
                runner.source(".", self.base)

    def test_duplicate_guard(self):
        with self.assertRaisesRegex(ValueError, "seed no longer applicable"):
            runner.replay(b"if positive and number == ZERO:" * 2, runner.validate(*self.args))

    def test_probe_limits(self):
        for data, code, reason in [
            (None, 0, "timeout"),
            (b"x" * 4097, 0, "excess output"),
            (b"x", 1, "probe failed"),
            (b"\xff", 0, "ascii"),
            (b"x\ny", 0, "extra results"),
        ]:
            with (
                self.subTest(reason=reason),
                patch.object(runner.subprocess, "Popen") as popen,
                patch.object(runner.select, "select", return_value=([1] if data else [], [], [])),
                patch.object(runner.os, "read", side_effect=[data, b""]),
            ):
                proc = popen.return_value.__enter__.return_value
                proc.wait.return_value = code
                proc.poll.return_value = None
                with self.assertRaisesRegex(ValueError, reason):
                    runner.isolated(b"module", ["1"])
                proc.kill.assert_called_once()

    def test_cli_reports(self):
        for event, ref, passed in [
            ("pull_request", "refs/pull/391/merge", True),
            ("workflow_dispatch", "refs/heads/develop", False),
        ]:
            candidate = "b" * 40
            tool = candidate if passed else self.base
            env = dict(GITHUB_EVENT_NAME=event, GITHUB_REF=ref, TOOL_SHA=tool, GITHUB_SHA=tool, REGISTRATION_ID="129")
            with (
                self.subTest(event=event),
                tempfile.TemporaryDirectory() as directory,
                chdir(directory),
                patch.dict(os.environ, env),
                redirect_stdout(StringIO()),
            ):
                args = [self.base, "42", "1"]
                with (
                    patch("sys.argv", ["cli", "register", *args]),
                    patch.object(runner, "now", return_value="2026-12-13T01:00:00Z"),
                ):
                    runner.main()
                pin = runner.pin(strict_load(Path("registration.json")))
                argv = ["cli", "replay", *args, "--candidate", candidate, "--repo", ".", "--pin", pin]
                failures = {"candidate": [], "seeded": [1] if passed else []}
                with (
                    patch("sys.argv", argv),
                    patch.object(runner, "now", return_value="2026-12-13T01:00:01Z"),
                    patch.object(runner, "source"),
                    patch.object(runner.subprocess, "run"),
                    patch.object(runner, "replay", return_value=failures),
                ):
                    if passed:
                        runner.main()
                    else:
                        with self.assertRaisesRegex(ValueError, "unexpected acceptance outcome"):
                            runner.main()
                report = strict_load(Path("replay.json"))
                self.assertEqual(report["verdict"], "passed" if passed else "failed")
                self.assertEqual(report["candidate_base"], self.base if passed else None)
                self.assertEqual(report["registration_artifact_id"], 129)
                self.assertEqual(report["expected_failures"], {"candidate": [], "seeded": [1]})
                self.assertEqual(report["custody"], "unsigned-runner-clock")
                self.assertEqual((report["event"], report["ref"], report["tool_sha"]), (event, ref, tool))

    def test_reject_context_before_reading_registration(self):
        sha = "a" * 40
        env = dict(
            GITHUB_EVENT_NAME="pull_request",
            GITHUB_REF="refs/pull/391/merge",
            TOOL_SHA=sha,
            GITHUB_SHA=sha,
            REGISTRATION_ID="1",
        )
        dispatch = dict(GITHUB_EVENT_NAME="workflow_dispatch", GITHUB_REF="refs/heads/develop")
        for change in (
            dict(TOOL_SHA="b" * 40),
            dict(TOOL_SHA="z" * 40, GITHUB_SHA="z" * 40),
            dict(GITHUB_EVENT_NAME="workflow_dispatch"),
            dispatch | dict(TOOL_SHA="b" * 40, GITHUB_SHA="b" * 40),
            dict(TOOL_SHA="b" * 40, GITHUB_SHA="b" * 40),
            dict(GITHUB_REF="refs/heads/develop"),
            dict(GITHUB_EVENT_NAME="push"),
            dict(REGISTRATION_ID="0"),
            dict(REGISTRATION_ID=""),
        ):
            with (
                self.subTest(change=change),
                tempfile.TemporaryDirectory() as d,
                chdir(d),
                patch.dict(os.environ, env | change, clear=True),
                patch("sys.argv", ["cli", "replay", sha, "42", "1", "--candidate", sha]),
            ):
                with self.assertRaises(ValueError):
                    runner.main()
                self.assertFalse(Path("replay.json").exists())
