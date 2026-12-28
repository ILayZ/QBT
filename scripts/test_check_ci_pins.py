"""Tests for scripts/check_ci_pins.py.

Run from the repository root: ``python -m unittest discover -s scripts -p 'test_check_ci_pins.py' -v``.
Each case copies the inputs the checker reads into a temporary tree, breaks one
of them, and runs the checker there.
"""

from __future__ import annotations

import importlib.util
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/check_ci_pins.py"
INPUTS = [
    ".github",
    "compose.yaml",
    "Dockerfile",
    "apps/agents/deploy/Dockerfile",
    "verification/paper-order/check.sh",
    "apps/platform/requirements.txt",
    "apps/platform/requirements.lock",
    "apps/platform/requirements-dev.in",
    "apps/platform/requirements-dev.lock",
    "apps/mcp/requirements.txt",
    "apps/mcp/requirements.lock",
    "scripts/check_ci_pins.py",
]
MCP_INSTALL = '"$RUNNER_TEMP/mcp-locked/bin/python" -m pip install --require-hashes -r apps/mcp/requirements.lock'
MCP_AUDIT = "pip-audit --require-hashes --disable-pip -r apps/mcp/requirements.lock"


def load_checker():
    spec = importlib.util.spec_from_file_location("check_ci_pins", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class CheckerTree(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        for name in INPUTS:
            source, target = ROOT / name, self.root / name
            target.parent.mkdir(parents=True, exist_ok=True)
            if source.is_dir():
                shutil.copytree(source, target)
            else:
                shutil.copy2(source, target)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def edit(self, name: str, old: str, new: str) -> None:
        path = self.root / name
        text = path.read_text()
        self.assertIn(old, text, f"{old!r} not found in {name}")
        path.write_text(text.replace(old, new))

    def run_checker(self) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(self.root / "scripts/check_ci_pins.py")],
            capture_output=True, text=True, check=False,
        )

    def assert_fails(self, message: str) -> None:
        result = self.run_checker()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(message, result.stderr)

    def test_repository_passes(self) -> None:
        result = self.run_checker()
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_lock_outside_source_range_fails(self) -> None:
        self.edit("apps/mcp/requirements.txt", "mcp>=2.3.0,<3", "mcp>=2.99,<3")
        self.assert_fails("does not satisfy >=2.99 from apps/mcp/requirements.txt")

    def test_lock_above_source_ceiling_fails(self) -> None:
        self.edit("apps/mcp/requirements.txt", "httpx>=0.29.0,<1", "httpx>=0.28,<0.29")
        self.assert_fails("httpx==0.29.0 does not satisfy <0.29")

    def test_environment_marker_fails_closed(self) -> None:
        self.edit("apps/mcp/requirements.txt", "httpx>=0.29.0,<1", 'httpx>=0.29.0,<1; python_version < "3.13"')
        self.assert_fails("environment markers are not supported")

    def test_audit_without_hashed_install_fails(self) -> None:
        self.edit(".github/workflows/ci.yml", MCP_INSTALL, "true")
        self.assert_fails("apps/mcp/requirements.lock: no workflow installs it with pip install --require-hashes")

    def test_commented_install_does_not_count(self) -> None:
        self.edit(".github/workflows/ci.yml", MCP_INSTALL, "# " + MCP_INSTALL)
        self.assert_fails("no workflow installs it with pip install --require-hashes")

    def test_install_without_audit_fails(self) -> None:
        self.edit(".github/workflows/ci.yml", MCP_AUDIT, "true")
        self.assert_fails("apps/mcp/requirements.lock: is not audited with pip-audit")

    def test_branch_pin_needs_dated_comment(self) -> None:
        workflow = self.root / ".github/workflows/ci.yml"
        text = workflow.read_text()
        start = text.index("dtolnay/rust-toolchain@")
        end = text.index("\n", start)
        workflow.write_text(text[:start] + text[start:end].split(" #")[0] + " # master" + text[end:])
        self.assert_fails("must carry the comment '# master YYYY-MM-DD'")

    def test_tlc_digest_is_read_from_its_variable(self) -> None:
        other = "'" + "0" * 64 + "'"
        self.edit("verification/paper-order/check.sh", "tlc_sha256=", f"unrelated={other}\ntlc_sha256=")
        self.assertEqual(self.run_checker().returncode, 0)
        self.edit("verification/paper-order/check.sh", "tlc_sha256='936a", "tlc_sha256='036a")
        self.assert_fails("TLC_SHA256 differs")


class Specifiers(unittest.TestCase):
    def setUp(self) -> None:
        self.satisfies = load_checker().satisfies

    def test_comparisons(self) -> None:
        cases = [
            ("2.3.0", ">=", "2.3", True),
            ("2.3.0", "<", "3", True),
            ("3.0.0", "<", "3", False),
            ("3.0.0rc1", "<", "3", True),
            ("2.9.0.post0", ">=", "2.9.0", True),
            ("2.9.0.post0", "==", "2.9.0", False),
            ("1.65.3", "==", "1.65.3", True),
            ("0.20.1", "~=", "0.20", True),
            ("1.0", "~=", "0.20", False),
            ("2.17.4", "==", "2.17.*", True),
            ("2.18", "!=", "2.17.*", True),
        ]
        for version, op, bound, expected in cases:
            with self.subTest(version=version, op=op, bound=bound):
                self.assertIs(self.satisfies(version, op, bound), expected)

    def test_unsupported_versions_are_not_guessed(self) -> None:
        self.assertIsNone(self.satisfies("1.0+local", ">=", "1.0"))
        self.assertIsNone(self.satisfies("1.0", "~=", "1"))


if __name__ == "__main__":
    unittest.main()
