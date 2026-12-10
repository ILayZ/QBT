from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

MODULE = [sys.executable, "-m", "apps.agents.lab_prereg"]
NAMES = ("plan", "prompt", "model", "dataset", "assumptions", "final-plan", "final-dataset")


def run(*args, **kwargs):
    return subprocess.run([str(x) for x in args], capture_output=True, check=True, **kwargs).stdout


def rehearsal(tmp_path):
    artifacts = {}
    for name in (*NAMES, "screen-report", "final-report"):
        artifacts[name] = tmp_path / name
        artifacts[name].write_text(f"fixture: {name}\n")
    keys = {}
    for role in ("anchor", "custodian"):
        secret, public = tmp_path / f"{role}.private", tmp_path / f"{role}.pub"
        run("openssl", "genpkey", "-algorithm", "Ed25519", "-out", secret)
        run("openssl", "pkey", "-in", secret, "-pubout", "-out", public)
        der = run("openssl", "pkey", "-pubin", "-in", public, "-outform", "DER")
        keys[role] = (secret, public, hashlib.sha256(der).hexdigest())
    commit = tmp_path / "commit.json"
    private_inputs = ["--final-plan", artifacts["final-plan"], "--final-dataset", artifacts["final-dataset"]]
    screen_inputs = [part for name in NAMES[:-2] for part in (f"--{name}", artifacts[name])]
    commit.write_bytes(
        run(*MODULE, "commit", "--run", "fixture", "--outcome", "captured", *screen_inputs, *private_inputs)
    )
    common = ["--commitment", commit, "--receipts", tmp_path, *screen_inputs]
    for role, (_, public, pin) in keys.items():
        common.extend((f"--{role}-key", public, f"--{role}-pin", pin))
    screen = ["--screen-report", artifacts["screen-report"]]
    final = ["--final-report", artifacts["final-report"]]

    def sign(event, at, role=None):
        data = {
            "anchor": [],
            "unlock": screen,
            "report": [*screen, *final, "--unlock-receipt", tmp_path / "unlock.json"],
        }
        subject = json.loads(run(*MODULE, "subject", "--commitment", commit, *data[event]))["subject"]
        receipt, signature = tmp_path / f"{event}.json", tmp_path / f"{event}.sig"
        receipt.write_bytes(run(*MODULE, "receipt", "--event", event, "--subject", subject, "--at", at))
        key = keys[role or ("anchor" if event == "anchor" else "custodian")][0]
        run("openssl", "pkeyutl", "-sign", "-rawin", "-inkey", key, "-in", receipt, "-out", signature)

    sign("anchor", "2026-01-01T10:00:00Z")
    sign("unlock", "2026-01-01T11:00:00Z")
    sign("report", "2026-01-01T12:00:00Z")

    def verify(phase, **options):
        inputs = {"screen": [], "unlock": screen, "final": [*screen, *final, *private_inputs]}[phase]
        flags = [part for name, value in options.items() for part in (f"--{name.replace('_', '-')}", value)]
        return subprocess.run(
            [str(x) for x in [*MODULE, "verify", phase, *common, *inputs, *flags]],
            capture_output=True,
            check=False,
        )

    return artifacts, keys, sign, verify


@unittest.skipUnless(shutil.which("openssl"), "OpenSSL is needed for detached-signature integration")
class LabPreregTests(unittest.TestCase):
    def setUp(self):
        tmp_dir = self.enterContext(tempfile.TemporaryDirectory())
        self.artifacts, self.keys, self.sign, self.verify = rehearsal(Path(tmp_dir))

    def test_three_phase_cli(self):
        for phase, state in (
            ("screen", "anchor_verified"),
            ("unlock", "unlock_verified"),
            ("final", "ready_for_human_review"),
        ):
            with self.subTest(phase=phase):
                result = self.verify(phase)
                self.assertEqual(result.returncode, 0, result.stderr)
                output = json.loads(result.stdout)
                self.assertEqual(output["state"], state)
                self.assertEqual(output["outcome"], "captured")
        self.artifacts["final-dataset"].unlink()
        self.assertEqual(self.verify("screen").returncode, 0)
        self.assertEqual(self.verify("unlock").returncode, 0)
        self.assertEqual(self.verify("final").returncode, 2)

    def test_freeze_rejects_mutated_artifacts(self):
        for name, path in self.artifacts.items():
            with self.subTest(artifact=name):
                original = path.read_bytes()
                try:
                    path.write_text("different artifact\n")
                    result = self.verify("final")
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertFalse(result.stdout)
                    self.assertIn(b"digest", result.stderr)
                finally:
                    path.write_bytes(original)

    def test_roles_and_order_must_match(self):
        self.assertEqual(self.verify("screen", anchor_pin="0" * 64).returncode, 2)
        result = self.verify("screen", custodian_key=self.keys["anchor"][1], custodian_pin=self.keys["anchor"][2])
        self.assertIn(b"distinct trusted keys", result.stderr)
        self.sign("unlock", "2026-01-01T11:00:00Z", "anchor")
        self.assertIn(b"signature", self.verify("unlock").stderr)
        self.sign("unlock", "2026-01-01T09:00:00Z")
        self.assertIn(b"anchor must precede human unlock", self.verify("unlock").stderr)
        self.sign("unlock", "2026-01-01T11:00:00Z")
        self.sign("report", "2026-01-01T10:30:00Z")
        self.assertIn(b"human unlock must precede final report", self.verify("final").stderr)
        self.sign("report", "2026-01-01T12:00:00Z")
        self.sign("unlock", "2026-01-01T11:01:00Z")
        self.assertIn(b"receipt does not bind", self.verify("final").stderr)
