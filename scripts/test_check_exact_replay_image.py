"""Exercise the Exact Repeat image evidence checker through its CLI entry point."""

import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from scripts.check_exact_replay_image import xxh3_128

SCRIPT = Path(__file__).with_name("check_exact_replay_image.py")
IMAGE = "ghcr.io/ilayz/qbt-platform@sha256:" + "a" * 64
CLI = b"archived platform qbt binary fixture"
FINGERPRINT = "aef506c4505e921e26648778d5535745"  # QBT xxhash-rust 0.8.21 digest128


class CheckExactReplayImageTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.image = root / "platform-image.txt"
        self.checksums = root / "platform-checksums.txt"
        self.cli = root / "qbt"
        self.manifest = root / "manifest.json"
        self.image.write_text(IMAGE + "\n")
        self.cli.write_bytes(CLI)
        self.write_checksums(FINGERPRINT)
        self.write_manifest({
            "version": 1, "executable_xxh3_128": FINGERPRINT, "bars_xxh3_128": "2" * 32, "spec": {},
        })

    def write_checksums(self, fingerprint):
        sha256 = hashlib.sha256(CLI).hexdigest()
        text = f"{sha256}  /usr/local/bin/qbt\n# xxh3-128 {fingerprint}  /usr/local/bin/qbt\n"
        self.write_checksum_bytes(text.encode())

    def write_checksum_bytes(self, raw):
        self.checksums.write_bytes(raw)
        self.checksums_sha = hashlib.sha256(raw).hexdigest()

    def write_manifest(self, value):
        self.manifest.write_text(json.dumps(value))
        self.manifest_sha = hashlib.sha256(self.manifest.read_bytes()).hexdigest()

    def invoke(self, image=IMAGE):
        return subprocess.run(
            [sys.executable, str(SCRIPT), "--expected-image", image, "--expected-manifest-sha256",
             self.manifest_sha, "--expected-platform-checksums-sha256", self.checksums_sha,
             "--manifest", str(self.manifest), "--platform-image", str(self.image),
             "--platform-checksums", str(self.checksums), "--extracted-cli", str(self.cli)],
            text=True, capture_output=True, check=False,
        )

    def assert_blocked(self, message):
        result = self.invoke()
        self.assertEqual(result.returncode, 1, result)
        self.assertEqual(result.stdout, "")
        self.assertIn(message, result.stderr)

    def test_archived_run_identity_and_no_replay(self):
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {
            "status": "identity_matched", "image": IMAGE, "manifest_sha256": self.manifest_sha,
            "platform_checksums_sha256": self.checksums_sha,
            "cli_sha256": hashlib.sha256(CLI).hexdigest(), "cli_xxh3_128": FINGERPRINT,
            "replay_executed": False,
        })

    def test_archived_portfolio_identity(self):
        self.write_manifest({
            "version": 1, "kind": "portfolio", "executable_xxh3_128": FINGERPRINT,
            "legs": [{"symbol": "BTC", "bars_xxh3_128": "2" * 32}], "spec": {},
        })
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_missing_historical_binary(self):
        self.cli.unlink()
        self.assert_blocked("historical CLI is missing")

    def test_same_size_substitute_binary(self):
        self.cli.write_bytes(b"x" * len(CLI))
        self.assert_blocked("extracted CLI bytes differ")

    def test_rejects_matching_semantics_with_a_different_build(self):
        self.write_checksums("3" * 32)
        self.assert_blocked("does not match the original replay executable")

    def test_rejects_mutable_tag(self):
        result = self.invoke("ghcr.io/ilayz/qbt-platform:latest")
        self.assertEqual(result.returncode, 1)
        self.assertIn("not a tag", result.stderr)

    def test_rejects_different_immutable_image(self):
        self.image.write_text(IMAGE[:-1] + "b\n")
        self.assert_blocked("release image file does not match")

    def test_rejects_manifest_replacement(self):
        self.manifest.write_bytes(self.manifest.read_bytes() + b"\n")
        self.assert_blocked("manifest bytes differ")

    def test_rejects_duplicate_manifest_field_even_when_hash_matches(self):
        raw = f'{{"version":2,"version":1,"executable_xxh3_128":"{FINGERPRINT}"}}'.encode()
        self.manifest.write_bytes(raw)
        self.manifest_sha = hashlib.sha256(raw).hexdigest()
        self.assert_blocked("duplicate key")

    def test_rejects_incomplete_release_checksum_file(self):
        self.write_checksum_bytes(self.checksums.read_bytes().splitlines(keepends=True)[0])
        self.assert_blocked("expected one SHA-256 and one xxh3-128")

    def test_xxh3_matches_canonical_128_bit_hex(self):
        self.assertEqual(xxh3_128(b""), "99aa06d3014798d86001c324468d497f")

    def test_sha256_is_not_sufficient_when_executable_fingerprint_differs(self):
        self.write_manifest({
            "version": 1, "executable_xxh3_128": "3" * 32, "bars_xxh3_128": "2" * 32, "spec": {},
        })
        self.write_checksums("3" * 32)
        self.assert_blocked("extracted CLI xxh3-128 differs")

    def test_checksums_require_an_independent_pin(self):
        self.checksums.write_bytes(self.checksums.read_bytes() + b"\n")
        self.assert_blocked("differs from the trusted recorded SHA-256")

    def test_invalid_archive_inputs(self):
        for raw, reason in [
            (b"\xff", "not readable JSON"),
            (b'{"version": NaN}', "non-JSON constant"),
            (b"x" * (16 * 1024 * 1024 + 1), "exceeds the supported size"),
        ]:
            with self.subTest(reason=reason):
                self.manifest.write_bytes(raw)
                self.manifest_sha = hashlib.sha256(raw).hexdigest()
                self.assert_blocked(reason)

    def test_manifest_strict_envelope(self):
        common = {"version": 1, "executable_xxh3_128": FINGERPRINT, "spec": {}}
        inputs = [
            ({**common, "legs": [{}], "kind": "portfolio"}, "invalid portfolio leg"),
            ({**common, "legs": [{}], "kind": "portfolio", "bars_xxh3_128": "2" * 32}, "portfolio replay"),
            ({**common, "unknown": True, "bars_xxh3_128": "2" * 32}, "run replay"),
        ]
        for value, reason in inputs:
            with self.subTest(reason=reason):
                self.write_manifest(value)
                self.assert_blocked(reason)

    def test_uppercase_expected_sha(self):
        self.manifest_sha = self.manifest_sha.upper()
        self.assert_blocked("expected a lowercase SHA-256")

    def test_extracted_cli_must_be_readable(self):
        self.cli.unlink()
        self.cli.mkdir()
        self.assert_blocked("historical CLI is missing or unreadable")


if __name__ == "__main__":
    unittest.main()
