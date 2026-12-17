import gzip
import hashlib
import io
import json
import tarfile
import tempfile
import unittest
from pathlib import Path

from release_oci_candidate import CONFIG, MANIFEST, SOURCE_LABEL, candidate, file_digest, inventory

SOURCE = "4" * 40


def digest(body):
    return "sha256:" + hashlib.sha256(body).hexdigest()


def make_candidate(path, *, stored_layer=b"test layer", configured_layer=b"test layer", architecture="amd64",
                   corrupt_blob=False, duplicate=False):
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
            "os": "linux", "architecture": architecture, "config": {"Labels": {SOURCE_LABEL: SOURCE}},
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


if __name__ == "__main__":
    unittest.main()
