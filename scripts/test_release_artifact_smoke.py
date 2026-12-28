import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import release_artifact_smoke as smoke

SOURCE = "1" * 40


class ReleaseArtifactSmoke(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.bin = self.root / "qbt"
        self.bin.write_bytes(b"synthetic release binary")
        self.tar = self.root / "qbt-platform.tar.gz"
        self.tar.write_bytes(b"synthetic saved image")

    def execute(self, *, mismatch=False, no_fill=False):
        def fake(binary, work, *args):
            self.assertEqual(binary, self.bin)
            work = Path(work)
            self.assertEqual((work / "bars.csv").read_bytes(), smoke.FIXTURE.encode("ascii"))
            if args[0] == "inspect-dataset":
                return json.dumps({"schema_version": 1, "row_count": 3, "timeframe": "1h"})
            if args[0] == "run":
                result = "skipped" if no_fill else "filled"
                (work / "orders.csv").write_text(f"side,status\nbuy,{result}\n", encoding="utf-8")
                (work / "run.json").write_text("{}", encoding="utf-8")
                (work / "run.html").write_text("<html/>", encoding="utf-8")
            elif args[0] == "replay":
                ledger = (work / "orders.csv").read_bytes()
                (work / "repeat.csv").write_bytes(ledger + (b"\n" if mismatch else b""))
                (work / "repeat.html").write_text("<html/>", encoding="utf-8")
            else:
                self.fail(f"unexpected CLI request: {args}")
            return ""

        with patch.object(smoke, "run_cli", side_effect=fake):
            return smoke.smoke(self.bin, SOURCE)

    def test_binary_receipt_rejects_replaced_bytes_and_stale_source(self):
        receipt = self.execute()
        smoke.verify(self.bin, receipt, SOURCE, "binary")
        with self.assertRaisesRegex(ValueError, "stale"):
            smoke.verify(self.bin, receipt, "2" * 40, "binary")
        self.bin.write_bytes(b"replacement binary")
        with self.assertRaisesRegex(ValueError, "exact artifact bytes"):
            smoke.verify(self.bin, receipt, SOURCE, "binary")

    def test_image_receipt_binds_saved_archive_and_loaded_id(self):
        receipt = smoke.record_image(self.tar, "sha256:" + "3" * 64, self.execute(), SOURCE)
        self.assertEqual(receipt["embedded_binary_sha256"], smoke.sha256(self.bin))
        smoke.verify(self.tar, receipt, SOURCE, "image_archive")
        self.tar.write_bytes(b"different saved image")
        with self.assertRaisesRegex(ValueError, "exact artifact bytes"):
            smoke.verify(self.tar, receipt, SOURCE, "image_archive")

    def test_pre_save_image_checksum_must_match_reloaded_binary(self):
        receipt = smoke.record_image(self.tar, "sha256:" + "3" * 64, self.execute(), SOURCE)
        checksums = self.root / "platform-checksums.txt"
        matched = f"{smoke.sha256(self.bin)}  /usr/local/bin/qbt\n"
        checksums.write_text(matched, encoding="utf-8")
        smoke.verify_platform_checksum(checksums, receipt, SOURCE)
        for text in (matched + matched, "0" * 64 + "  /usr/local/bin/qbt\n"):
            checksums.write_text(text, encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "executable checksum"):
                smoke.verify_platform_checksum(checksums, receipt, SOURCE)

    def test_replay_must_exercise_fill_and_match_original(self):
        with self.assertRaisesRegex(ValueError, "real fill"):
            self.execute(no_fill=True)
        with self.assertRaisesRegex(ValueError, "differ"):
            self.execute(mismatch=True)

    def test_image_receipt_requires_valid_binary_evidence(self):
        with self.assertRaisesRegex(ValueError, "invalid"):
            smoke.record_image(self.tar, "sha256:" + "3" * 64, {"result": "pass"}, SOURCE)
        with self.assertRaisesRegex(ValueError, "loaded image ID"):
            smoke.record_image(self.tar, "invalid", self.execute(), SOURCE)


if __name__ == "__main__":
    unittest.main()
