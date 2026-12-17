"""Verify a single-platform OCI archive and its exact Syft inventory before promotion."""

import argparse
import gzip
import hashlib
import json
import tarfile
from pathlib import Path

from check_image_scan_evidence import COMMIT, DIGEST, objects, read_evidence

MANIFEST = "application/vnd.oci.image.manifest.v1+json"
CONFIG = "application/vnd.oci.image.config.v1+json"
SOURCE_LABEL = "org.opencontainers.image.revision"


def file_digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def read_json(archive, name, size_limit=1 << 20):
    member = archive.getmember(name)
    if not member.isfile() or not 1 <= member.size <= size_limit:
        raise ValueError(f"invalid OCI metadata: {name}")
    with archive.extractfile(member) as stream:
        result = json.load(stream, object_pairs_hook=objects)
    if not isinstance(result, dict):
        raise ValueError(f"invalid OCI object: {name}")
    return result


def blob(archive, descriptor, media=None):
    digest = descriptor.get("digest")
    size = descriptor.get("size")
    if (not isinstance(digest, str) or not DIGEST.fullmatch(digest)
            or type(size) is not int or size < 1 or (media and descriptor.get("mediaType") != media)):
        raise ValueError("invalid OCI blob descriptor")
    name = "blobs/sha256/" + digest.removeprefix("sha256:")
    member = archive.getmember(name)
    if not member.isfile() or member.size != size:
        raise ValueError("OCI blob length or type differs from descriptor")
    with archive.extractfile(member) as stream:
        if "sha256:" + hashlib.file_digest(stream, "sha256").hexdigest() != digest:
            raise ValueError("OCI blob hash differs from descriptor")
    return name


def candidate(path, source, tested_config):
    if not COMMIT.fullmatch(source) or not DIGEST.fullmatch(tested_config):
        raise ValueError("invalid source or smoke-tested image config")
    with tarfile.open(path, "r:") as archive:
        members = archive.getmembers()
        if len({member.name for member in members}) != len(members):
            raise ValueError("duplicate OCI archive paths")
        if read_json(archive, "oci-layout").get("imageLayoutVersion") != "1.0.0":
            raise ValueError("unsupported OCI layout")
        index = read_json(archive, "index.json")
        manifests = index["manifests"]
        if index.get("schemaVersion") != 2 or not isinstance(manifests, list) or len(manifests) != 1:
            raise ValueError("expected exactly one OCI image")
        manifest = read_json(archive, blob(archive, manifests[0], MANIFEST))
        if (manifest.get("schemaVersion") != 2 or manifest.get("mediaType", MANIFEST) != MANIFEST
                or "subject" in manifest or "artifactType" in manifest):
            raise ValueError("expected a single OCI image manifest")
        config_desc = manifest["config"]
        config = read_json(archive, blob(archive, config_desc, CONFIG))
        if (config_desc["digest"] != tested_config
                or (config.get("os"), config.get("architecture")) != ("linux", "amd64")
                or config["config"]["Labels"].get(SOURCE_LABEL) != source):
            raise ValueError("OCI image does not match the smoke-tested Linux AMD64 source/config")
        layers = manifest["layers"]
        diff_ids = config["rootfs"]["diff_ids"]
        if not isinstance(layers, list) or not layers or len(layers) != len(diff_ids):
            raise ValueError("OCI layers do not match the image configuration")
        for layer, diff_id in zip(layers, diff_ids, strict=True):
            layer_type = layer.get("mediaType")
            if layer_type not in {
                "application/vnd.oci.image.layer.v1.tar",
                "application/vnd.oci.image.layer.v1.tar+gzip",
            }:
                raise ValueError("unexpected OCI image layer media type")
            name = blob(archive, layer)
            with archive.extractfile(name) as stream:
                if layer_type.endswith("+gzip"):
                    with gzip.GzipFile(fileobj=stream) as expanded:
                        decoded_digest = hashlib.file_digest(expanded, "sha256").hexdigest()
                else:
                    decoded_digest = layer["digest"].removeprefix("sha256:")
            if diff_id != "sha256:" + decoded_digest:
                raise ValueError("uncompressed OCI layer differs from the smoke-tested config")
    return {
        "schema": "qbt-release-oci-candidate-v1",
        "source_commit": source,
        "image_digest": manifests[0]["digest"],
        "config_digest": tested_config,
        "archive_sha256": file_digest(path),
    }


def inventory(candidate_record, sbom):
    if sbom["descriptor"]["name"] != "syft":
        raise ValueError("expected a Syft inventory")
    metadata = sbom["source"]["metadata"]
    if (metadata.get("manifestDigest"), metadata.get("imageID")) != (
        candidate_record["image_digest"], candidate_record["config_digest"]
    ):
        raise ValueError("Syft inventory does not identify this exact OCI manifest/config")
    counts = {kind: sum(item.get("type") == kind for item in sbom["artifacts"]) for kind in ("deb", "python")}
    if not all(counts.values()):
        raise ValueError("Syft inventory lacks Debian OS or Python package coverage")
    return counts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", required=True, type=Path)
    parser.add_argument("--tested-config", required=True)
    parser.add_argument("--source", required=True)
    parser.add_argument("--sbom", required=True, type=Path)
    args = parser.parse_args()
    try:
        record = candidate(args.archive, args.source, args.tested_config)
        record["package_counts"] = inventory(record, read_evidence(args.sbom))
        record["sbom_sha256"] = file_digest(args.sbom)
        print(json.dumps(record, sort_keys=True))
    except (OSError, ValueError, tarfile.TarError, KeyError, TypeError, AttributeError, EOFError) as error:
        parser.exit(2, f"OCI candidate verification blocked: {error}\n")


if __name__ == "__main__":
    main()
