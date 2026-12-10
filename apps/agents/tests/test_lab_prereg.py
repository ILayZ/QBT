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

    return artifacts, keys, sign, verify, commit, [*screen_inputs, *private_inputs]


@unittest.skipUnless(shutil.which("openssl"), "OpenSSL is needed for detached-signature integration")
class LabPreregTests(unittest.TestCase):
    def setUp(self):
        tmp_dir = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(tmp_dir)
        self.artifacts, self.keys, self.sign, self.verify, self.commit, self.inputs = rehearsal(self.root)

    def rejected(self, result, message):
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertFalse(result.stdout)
        self.assertIn(message, result.stderr)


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
                self.assertEqual(output["run"], "fixture")
                self.assertEqual(output["anchor_at"], "2026-01-01T10:00:00Z")
                events = {"screen": ("anchor",), "unlock": ("anchor", "unlock"),
                          "final": ("anchor", "unlock", "report")}
                for event in events[phase]:
                    raw = (self.root / f"{event}.json").read_bytes()
                    self.assertEqual(output[f"{event}_receipt_sha256"], hashlib.sha256(raw).hexdigest())
                if phase == "final":
                    self.assertEqual(output["report_at"], "2026-01-01T12:00:00Z")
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
                    expected = {
                        "screen-report": b"unlock: receipt does not bind",
                        "final-report": b"report: receipt does not bind",
                        "final-plan": b"final input digest mismatch",
                        "final-dataset": b"final input digest mismatch",
                    }.get(name, b"screen input digest mismatch")
                    self.rejected(self.verify("final"), expected)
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

    def test_artifact_roles_cannot_share_bytes(self):
        for target, source, expected in (
            ("final-dataset", "dataset", b"screen and final datasets must not be identical"),
            ("prompt", "plan", b"screen artifact roles must have distinct digests"),
        ):
            with self.subTest(target=target):
                path = self.artifacts[target]
                original = path.read_bytes()
                try:
                    path.write_bytes(self.artifacts[source].read_bytes())
                    command = [*MODULE, "commit", "--run", "fixture", "--outcome", "captured", *self.inputs]
                    failed = subprocess.run(
                        [str(x) for x in command],
                        capture_output=True,
                        check=False,
                    )
                    self.rejected(failed, expected)
                finally:
                    path.write_bytes(original)
        self.artifacts["final-report"].write_bytes(self.artifacts["screen-report"].read_bytes())
        self.sign("report", "2026-01-01T12:00:00Z")
        self.rejected(self.verify("final"), b"screen and final reports must not be identical")

    def test_commitment_and_receipt_substitutions(self):
        original = self.commit.read_bytes()
        self.commit.write_bytes(original.replace(b'"run":"fixture"', b'"run":"other"'))
        self.rejected(self.verify("screen"), b"anchor: receipt does not bind")
        self.commit.write_bytes(original)
        self.sign("anchor", "2026-01-01T10:00:00Z", "custodian")
        self.rejected(self.verify("screen"), b"OpenSSL rejected the key or signature")
        self.sign("anchor", "2026-01-01T10:00:00Z")
        receipt = self.root / "anchor.json"
        receipt.write_text(json.dumps(json.loads(receipt.read_bytes())) + "\n")
        self.rejected(self.verify("screen"), b"expected a canonical JSON object")
        self.sign("anchor", "2026-01-01T10:00:00Z")
        (self.root / "report.json").write_bytes((self.root / "unlock.json").read_bytes())
        self.rejected(self.verify("final"), b"report: receipt does not bind")

    def test_signature_tampering_and_pin_format(self):
        self.rejected(self.verify("screen", anchor_pin="F" * 64), b"expected a bare lowercase")
        file = self.root / "anchor.sig"
        original = file.read_bytes()
        file.write_bytes(bytes([original[0] ^ 1]) + original[1:])
        self.rejected(self.verify("screen"), b"OpenSSL rejected the key or signature")
        for changed in (original[:-1], original + b"x"):
            with self.subTest(length=len(changed)):
                file.write_bytes(changed)
                self.rejected(self.verify("screen"), b"expected a detached Ed25519 signature")
        file.write_bytes(original)
        secret, public = self.root / "other.private", self.root / "other.pub"
        run("openssl", "genpkey", "-algorithm", "EC", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-out", secret)
        run("openssl", "pkey", "-in", secret, "-pubout", "-out", public)
        der = run("openssl", "pkey", "-pubin", "-in", public, "-outform", "DER")
        other = self.verify("screen", anchor_key=public, anchor_pin=hashlib.sha256(der).hexdigest())
        self.rejected(other, b"expected an Ed25519 public key")

    def test_verifier_rejects_files_for_another_phase(self):
        failed = self.verify("screen", final_dataset=self.artifacts["final-dataset"])
        self.rejected(failed, b"screen requires exactly these phase-specific files: none")
