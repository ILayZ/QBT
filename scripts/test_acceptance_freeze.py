import hashlib
import tempfile
import unittest
from pathlib import Path

from acceptance_freeze import digest, freeze, verify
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
            repository="ILayZ/QBT", issue=376, revision=1, base_sha="a" * 40, inputs_sha256=digest(self.inputs)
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
