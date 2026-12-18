import gzip
import hashlib
import io
import json
import subprocess
import tarfile
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from release_oci_candidate import (
    CONFIG,
    GRYPE_LINUX_AMD64_SHA256,
    MANIFEST,
    SOURCE_LABEL,
    candidate,
    file_digest,
    inventory,
    scan,
    validate_report,
)

SOURCE = "4" * 40


def digest(body):
    return "sha256:" + hashlib.sha256(body).hexdigest()


def make_candidate(path, *, stored_layer=b"test layer", configured_layer=b"test layer", architecture="amd64",
                   corrupt_blob=False, duplicate=False, source=SOURCE):
    with tarfile.open(path, "w") as archive:
        def add(name, data):
            body = json.dumps(data).encode() if isinstance(data, dict) else data
            info = tarfile.TarInfo(name)
            info.size = len(body)
            archive.addfile(info, io.BytesIO(body))

        def blob(data, media, *, corrupt=False):
            body = json.dumps(data).encode() if isinstance(data, dict) else data
            ref = digest(body)
            add(f"blobs/sha256/{ref[7:]}", body[:-1] + b"!" if corrupt else body)
            return {"size": len(body), "digest": ref, "mediaType": media}

        add("oci-layout", {"imageLayoutVersion": "1.0.0"})
        if duplicate:
            add("oci-layout", {"imageLayoutVersion": "1.0.0"})
        layer = blob(gzip.compress(stored_layer), "application/vnd.oci.image.layer.v1.tar+gzip", corrupt=corrupt_blob)
        config = blob({
            "os": "linux", "architecture": architecture, "config": {"Labels": {SOURCE_LABEL: source}},
            "rootfs": {"type": "layers", "diff_ids": [digest(configured_layer)]},
        }, CONFIG)
        manifest = blob({"schemaVersion": 2, "config": config, "layers": [layer]}, MANIFEST)
        add("index.json", {"schemaVersion": 2, "manifests": [manifest]})
    return config["digest"], manifest["digest"]


class OCIReleaseCandidateTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.archive = Path(directory.name) / "candidate.tar"

    def test_digest_and_inventory_match(self):
        config, manifest = make_candidate(self.archive)
        receipt = candidate(self.archive, SOURCE, config)
        self.assertEqual(receipt["image_digest"], manifest)
        self.assertEqual(receipt["archive_sha256"], file_digest(self.archive))
        sbom = {
            "descriptor": {"name": "syft"},
            "source": {"metadata": {"imageID": config, "manifestDigest": manifest}},
            "artifacts": [{"type": "deb"}, {"type": "python"}],
        }
        self.assertEqual(inventory(receipt, sbom), {"deb": 1, "python": 1})
        sbom["artifacts"].pop()
        with self.assertRaisesRegex(ValueError, "coverage"):
            inventory(receipt, sbom)
        sbom["source"]["metadata"]["manifestDigest"] = f"sha256:{'5' * 64}"
        with self.assertRaisesRegex(ValueError, "exact OCI manifest"):
            inventory(receipt, sbom)

    def test_wrong_platform_source_or_config(self):
        config, _ = make_candidate(self.archive, architecture="arm64")
        with self.assertRaisesRegex(ValueError, "AMD64"):
            candidate(self.archive, SOURCE, config)
        config, _ = make_candidate(self.archive)
        with self.assertRaisesRegex(ValueError, "source/config"):
            candidate(self.archive, "3" * 40, config)
        with self.assertRaisesRegex(ValueError, "source/config"):
            candidate(self.archive, SOURCE, f"sha256:{'6' * 64}")

    def test_changed_layer_cannot_reuse_smoke_config(self):
        config, _ = make_candidate(self.archive, stored_layer=b"changed layer")
        with self.assertRaisesRegex(ValueError, "uncompressed OCI layer"):
            candidate(self.archive, SOURCE, config)

    def test_corrupt_layer_and_duplicate_entries(self):
        config, _ = make_candidate(self.archive, corrupt_blob=True)
        with self.assertRaisesRegex(ValueError, "blob hash"):
            candidate(self.archive, SOURCE, config)
        config, _ = make_candidate(self.archive, duplicate=True)
        with self.assertRaisesRegex(ValueError, "duplicate"):
            candidate(self.archive, SOURCE, config)


class ReportTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 17, 23, 0, 0, tzinfo=UTC)
        self.started = self.now - timedelta(seconds=2)
        self.record = {"image_digest": digest(b"image"), "config_digest": digest(b"config")}
        self.report = {
            "source": {"type": "image", "target": {
                "imageID": self.record["config_digest"], "manifestDigest": self.record["image_digest"],
            }},
            "matches": [],
            "descriptor": {
                "name": "grype", "version": "0.122.1", "timestamp": self.now.isoformat(),
                "configuration": {
                    "only-fixed": False, "only-notfixed": False, "ignore-wontfix": "", "ignore": None,
                    "exclude": [], "vex-documents": None, "vex-add": [],
                    "include-matcher-suppressions": True,
                },
                "db": {"status": {"valid": True, "schemaVersion": "6.1.4",
                                  "built": (self.now - timedelta(hours=12)).isoformat()}},
            },
        }

    def validate(self):
        return validate_report(self.record, self.report, self.started, self.now)

    def test_clean_and_medium(self):
        self.assertEqual(self.validate()["findings"]["high"], 0)
        self.report["matches"] = [{"vulnerability": {"severity": "Medium"}}]
        self.assertEqual(self.validate()["findings"]["medium"], 1)

    def test_denies_blocking_unknown_or_filtered(self):
        for severity in ("High", "Critical", "Unknown"):
            self.report["matches"] = [{"vulnerability": {"severity": severity}}]
            with self.subTest(severity=severity), self.assertRaises(ValueError):
                self.validate()
        self.report["matches"] = []
        self.report["ignoredMatches"] = [{"test": "ignored"}]
        with self.assertRaisesRegex(ValueError, "suppressed"):
            self.validate()
        self.report.pop("ignoredMatches")
        self.report["descriptor"]["configuration"]["only-fixed"] = True
        with self.assertRaisesRegex(ValueError, "suppresses"):
            self.validate()

    def test_scanner_exit_status_is_diagnostic_without_raw_stderr(self):
        with (
            tempfile.TemporaryDirectory() as work,
            patch("release_oci_candidate.file_digest", return_value=GRYPE_LINUX_AMD64_SHA256),
            patch("release_oci_candidate.subprocess.run", return_value=subprocess.CompletedProcess([], 17)) as run,
        ):
            root = Path(work)
            with self.assertRaisesRegex(ValueError, r"^Grype execution failed \(exit status 17\)$"):
                scan(self.record, root / "sbom", root / "grype", root / "cache", root / "report")
        self.assertEqual(run.call_args.kwargs["stderr"], subprocess.DEVNULL)

    def test_denies_wrong_image_and_stale_database_or_replayed_report(self):
        self.report["source"]["target"]["manifestDigest"] = digest(b"other image")
        with self.assertRaisesRegex(ValueError, "exact OCI"):
            self.validate()
        self.report["source"]["target"]["manifestDigest"] = self.record["image_digest"]
        self.report["descriptor"]["timestamp"] = (self.started - timedelta(seconds=2)).isoformat()
        with self.assertRaisesRegex(ValueError, "current scan"):
            self.validate()
        self.report["descriptor"]["timestamp"] = self.now.isoformat()
        self.report["descriptor"]["db"]["status"]["built"] = (self.now - timedelta(hours=25)).isoformat()
        with self.assertRaisesRegex(ValueError, "stale"):
            self.validate()

    def test_missing_matches_does_not_count_as_clean(self):
        del self.report["matches"]
        with self.assertRaises(KeyError):
            self.validate()


if __name__ == "__main__":
    unittest.main()
