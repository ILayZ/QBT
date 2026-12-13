import hashlib
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from acceptance_freeze import digest, freeze, verify, verify_signed
from check_pr_evidence import canonical, policy


class FreezeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.inputs = Path(tmp.name) / "contract"
        self.inputs.write_bytes(b"Pending orders survive restart")
        self.bundle = Path(tmp.name) / "suite"
        self.bundle.write_bytes(b"restart test")
        self.task = dict(
            repository="ILayZ/QBT",
            issue=376,
            revision=1,
            issued_at="2026-12-13T00:59:00Z",
            base_sha="a" * 40,
            inputs_sha256=digest(self.inputs),
        )
        self.manifest = freeze(self.task, self.inputs, self.bundle, "model", "session", "2026-12-13T01:00:00Z")
        self.receipt = dict(
            manifest_sha256=hashlib.sha256(canonical(self.manifest).encode()).hexdigest(),
            recorded_at="2026-12-13T01:00:01Z",
            first_access_at="2026-12-13T01:00:02Z",
        )

    def check(self, **changes):
        args = dict(
            task=self.task, inputs=self.inputs, bundle=self.bundle, manifest=self.manifest, receipt=self.receipt
        )
        verify(**(args | changes))

    def test_valid(self):
        self.check()
        self.assertEqual(policy(["scripts/acceptance_freeze.py"])[0], "high")

    def test_stale(self):
        for change in (dict(issue=377), dict(revision=2), dict(base_sha="b" * 40), dict(issue=True)):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.check(task=self.task | change)

    def test_tampered(self):
        for change in (
            dict(model="other"),
            dict(session="other"),
            dict(extra=True),
            dict(task=self.task | {"revision": True}),
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.check(manifest=self.manifest | change)

    def test_chronology(self):
        for change in (
            dict(recorded_at="2026-12-13T00:59:59Z"),
            dict(first_access_at=self.receipt["recorded_at"]),
            dict(first_access_at="2026-12-13T00:59:59Z"),
            dict(first_access_at=None),
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.check(receipt=self.receipt | change)

    def test_modified_files(self):
        for path in (self.inputs, self.bundle):
            original = path.read_bytes()
            for replacement in (b"", b"changed"):
                path.write_bytes(replacement)
                with self.assertRaises(ValueError):
                    self.check()
            path.write_bytes(original)

    def test_receipt(self):
        for change in (dict(manifest_sha256="0" * 64), dict(manifest_sha256="bad"), dict(extra=True)):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.check(receipt=self.receipt | change)
        self.check(receipt=self.receipt | {"recorded_at": self.manifest["frozen_at"]})

    def test_task(self):
        for change in (
            dict(repository="other"),
            dict(base_sha="bad"),
            dict(revision=0),
            dict(extra=1),
            dict(issued_at=self.receipt["recorded_at"]),
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.check(task=self.task | change)
        for model, session in ((" ", "s"), ("m", "")):
            with self.assertRaises(ValueError):
                freeze(self.task, self.inputs, self.bundle, model, session, self.manifest["frozen_at"])
        self.task.pop("revision")
        self.assertIn("revision", self.manifest["task"])
        with self.assertRaises(ValueError):
            self.check()

    def test_file_types(self):
        link = self.bundle.with_name("link")
        link.symlink_to(self.bundle)
        with self.assertRaises(OSError):
            digest(link)
        link.unlink()
        os.mkfifo(link)
        with self.assertRaises(ValueError):
            digest(link)

    def test_documented_cli(self):
        root = Path(__file__).resolve().parents[1]
        doc = "docs/independent-acceptance.md"
        for path in (doc, "scripts/test_acceptance_freeze.py"):
            self.assertEqual(policy([path])[0], "high")
        example = (root / doc).read_text().split("```bash\n", 1)[1].split("\n```", 1)[0]
        out = subprocess.check_output(
            ["bash", "-c", example], cwd=root, env=dict(os.environ, TMPDIR=str(self.bundle.parent)), text=True
        )
        self.assertIn("Unsigned consistency only", out)

    def signed_fixture(self):
        keys = {}
        paths = []
        for role, field in (("custody", "recorded_at"), ("access", "first_access_at")):
            key = self.bundle.with_name(role + "-key")
            subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)], check=True)
            keys[role] = key.with_suffix(".pub").read_text().split()[1]
            path = self.bundle.with_name(role)
            paths.append(path)
            record = dict(source=role, session="session", manifest_sha256=self.receipt["manifest_sha256"])
            record[field] = self.receipt[field]
            path.write_text(canonical(record))
            subprocess.run(
                ["ssh-keygen", "-Y", "sign", "-f", str(key), "-n", "qbt-" + role + "-v1", str(path)],
                check=True,
                capture_output=True,
            )
        args = (self.task, self.inputs, self.bundle, self.manifest, *paths)
        return args, keys, paths, record

    def test_signed(self):
        args, keys, paths, record = self.signed_fixture()
        verify_signed(*args, keys)
        with self.assertRaisesRegex(ValueError, "same signer"):
            verify_signed(*args, dict.fromkeys(keys, keys["access"]))
        for change, reason in (
            (dict(source="custody"), "same source"),
            (dict(session="other"), "wrong session"),
            (dict(manifest_sha256="0" * 64), "different manifest"),
            (dict(first_access_at="2026-12-13T02:00:00Z"), "invalid access signature"),
        ):
            paths[1].write_text(canonical(record | change))
            with self.assertRaisesRegex(ValueError, reason):
                verify_signed(*args, keys)

    def test_signature_boundaries(self):
        args, keys, paths, _ = self.signed_fixture()
        custody = paths[0]
        raw = custody.read_bytes()
        custody.write_bytes(raw.replace(b"01:00:01", b"01:00:00"))
        from unittest.mock import patch

        with patch.dict(os.environ, PATH=""), self.assertRaisesRegex(ValueError, "invalid custody signature"):
            verify_signed(*args, keys)
        custody.write_bytes(raw)
        with self.assertRaisesRegex(ValueError, "invalid custody signature"):
            verify_signed(*args, dict(access=keys["custody"], custody=keys["access"]))
        sig = custody.with_suffix(".sig")
        sig.write_bytes(b"")
        with self.assertRaises(ValueError):
            verify_signed(*args, keys)
        sig.unlink()
        with self.assertRaises(ValueError):
            verify_signed(*args, keys)
        subprocess.run(
            [
                "ssh-keygen",
                "-Y",
                "sign",
                "-f",
                str(self.bundle.with_name("custody-key")),
                "-n",
                "qbt-access-v1",
                str(custody),
            ],
            check=True,
            capture_output=True,
        )
        with self.assertRaisesRegex(ValueError, "invalid custody signature"):
            verify_signed(*args, keys)
