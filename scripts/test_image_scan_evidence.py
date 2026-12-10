from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

DIGEST = "sha256:" + "a" * 64
COMMIT = "b" * 40
SCRIPT = Path(__file__).with_name("check_image_scan_evidence.py")
NOW = datetime.now(UTC).replace(microsecond=0)


def at(hours):
    return (NOW + timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")


def clean():
    return {
        "schema": "qbt-image-scan-v1", "image_digest": DIGEST, "source_commit": COMMIT,
        "scanned_at": at(-1), "scanner": {"name": "synthetic", "version": "1.0"},
        "database": {"version": "test-db", "updated_at": at(-2), "snapshot_ref": "read-only test snapshot"},
        "scopes": {"os": {"complete": True, "packages": 20}, "language": {"complete": True, "packages": 5}},
        "findings": [], "exceptions": [],
    }


def high():
    value = clean()
    finding = {"scope": "os", "advisory": "TEST-1", "package": "fixture-pkg", "version": "1.0"}
    value["findings"].append({
        **finding, "severity": "high", "actively_exploited": False, "remotely_reachable": True, "triage": None,
    })
    value["exceptions"].append({
        **finding, "image_digest": DIGEST, "reachable": True, "mitigation": "not exposed in release configuration",
        "mitigation_effective": True, "tracking_issue": "#fixture", "approver": "maintainer-fixture",
        "approved_at": at(-0.5), "expires_at": at(24), "next_patched_release_at": at(48),
    })
    return value


class ImageEvidenceTests(unittest.TestCase):
    def command(self, value, **overrides):
        with tempfile.TemporaryDirectory() as work:
            evidence = Path(work) / "evidence.json"
            evidence.write_text(value if isinstance(value, str) else json.dumps(value), encoding="utf-8")
            flags = {
                "evidence": evidence, "image-digest": DIGEST, "source-commit": COMMIT,
                "maintainer": "maintainer-fixture", **overrides,
            }
            return subprocess.run(
                [sys.executable, str(SCRIPT), *[str(p) for key, v in flags.items() for p in (f"--{key}", v)]],
                capture_output=True,
                text=True,
                check=False,
            )

    def assert_blocked(self, value, message, **overrides):
        result = self.command(value, **overrides)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertFalse(result.stdout)
        self.assertIn(f"BLOCK: {message}", result.stderr)

    def test_clean_and_active_exception(self):
        for evidence, exceptions in ((clean(), 0), (high(), 1)):
            with self.subTest(exceptions=exceptions):
                result = self.command(evidence)
                self.assertEqual(result.returncode, 0, result.stderr)
                summary = json.loads(result.stdout)
                self.assertEqual(summary["status"], "ready_for_maintainer_review")
                self.assertEqual(summary["active_exceptions"], exceptions)

    def test_digest_source_scope_and_staleness(self):
        self.assert_blocked(clean(), "image digest or source commit", **{"image-digest": "sha256:" + "c" * 64})
        self.assert_blocked(clean(), "image digest or source commit", **{"source-commit": "d" * 40})
        value = clean()
        value["scopes"]["language"]["packages"] = 0
        self.assert_blocked(value, "language package coverage is incomplete")
        value["scopes"].pop("language")
        self.assert_blocked(value, "scopes: expected exactly")
        value = clean()
        value["database"]["updated_at"] = at(-25)
        self.assert_blocked(value, "advisory database is older than 24 hours")
        value["database"]["updated_at"] = at(-0.5)
        self.assert_blocked(value, "database update, scan and review times must be chronological")
        value = clean()
        value["scanner"]["version"] = ""
        self.assert_blocked(value, "scanner.version")

    def test_unmatched_expired_and_unsafe_exceptions(self):
        value = high()
        value["exceptions"] = []
        self.assert_blocked(value, "unexcepted blocking finding")
        cases = {
            "expires_at": (at(-0.1), "exception approval/expiry is inactive"),
            "image_digest": ("sha256:" + "f" * 64, "exception is for a different image"),
            "version": ("2.0", "duplicate or unmatched blocking exception"),
            "approver": ("not-approved", "exception approver is not"),
            "mitigation_effective": (False, "active exploitation or remote reachability"),
            "next_patched_release_at": (at(1), "exception expires after the next patched release"),
        }
        for field, (replacement, expected) in cases.items():
            with self.subTest(field=field):
                value = high()
                value["exceptions"][0][field] = replacement
                self.assert_blocked(value, expected)

    def test_incomplete_normalization_fails_closed(self):
        self.assert_blocked('{"schema":"qbt-image-scan-v1","schema":"other"}', "duplicate JSON object key")
        value = clean()
        value.pop("findings")
        self.assert_blocked(value, "evidence: expected exactly")
        value = high()
        value["findings"][0]["severity"] = "medium"
        value["exceptions"] = []
        self.assert_blocked(value, "triage: expected exactly")
        value["findings"][0]["triage"] = {"owner": "fixture-owner", "review_at": at(48)}
        self.assertEqual(self.command(value).returncode, 0)
