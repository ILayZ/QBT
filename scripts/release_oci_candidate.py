"""Inspect and scan exact staged OCI archive bytes without allowing publication."""

import argparse
import gzip
import hashlib
import json
import os
import stat
import subprocess
import tarfile
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

from check_image_scan_evidence import COMMIT, DIGEST, objects, read_evidence

MANIFEST = "application/vnd.oci.image.manifest.v1+json"
CONFIG = "application/vnd.oci.image.config.v1+json"
MAX_ARCHIVE_BYTES = 4 << 30
MAX_LAYER_BYTES = 2 << 30
MAX_IMAGE_DECODED_BYTES = 6 << 30
CHUNK_BYTES = 1024 * 1024
SOURCE_LABEL = "org.opencontainers.image.revision"


def file_digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def stage_file(source, destination, maximum, *, executable=False):
    """Stage bounded bytes once, in a caller-owned private temporary directory."""
    with source.open("rb") as stream:
        metadata = os.fstat(stream.fileno())
        if not stat.S_ISREG(metadata.st_mode) or not 1 <= metadata.st_size <= maximum:
            raise ValueError("input must be a regular file within the size limit")
        total = 0
        with destination.open("xb") as output:
            while chunk := stream.read(CHUNK_BYTES):
                total += len(chunk)
                if total > maximum:
                    raise ValueError("input exceeds the size limit")
                output.write(chunk)
        if total != metadata.st_size:
            raise ValueError("input changed size during staging")
    destination.chmod(0o500 if executable else 0o400)


def decoded_digest(stream, maximum):
    digest = hashlib.sha256()
    size = 0
    while chunk := stream.read(CHUNK_BYTES):
        size += len(chunk)
        if size > maximum:
            raise ValueError("decoded OCI layer or image exceeds the size limit")
        digest.update(chunk)
    return digest.hexdigest(), size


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
    with path.open("rb") as body, tarfile.open(fileobj=body, mode="r:") as archive:
        if not 1 <= os.fstat(body.fileno()).st_size <= MAX_ARCHIVE_BYTES:
            raise ValueError("OCI archive exceeds the size limit")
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
        total_decoded = 0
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
                        layer_digest, layer_size = decoded_digest(
                            expanded, min(MAX_LAYER_BYTES, MAX_IMAGE_DECODED_BYTES - total_decoded),
                        )
                else:
                    layer_digest = layer["digest"].removeprefix("sha256:")
                    layer_size = layer["size"]
            total_decoded += layer_size
            if layer_size > MAX_LAYER_BYTES or total_decoded > MAX_IMAGE_DECODED_BYTES:
                raise ValueError("decoded OCI layer or image exceeds the size limit")
            if diff_id != "sha256:" + layer_digest:
                raise ValueError("uncompressed OCI layer differs from the smoke-tested config")
        body.seek(0)
        archive_sha256 = hashlib.file_digest(body, "sha256").hexdigest()
    return {
        "schema": "qbt-release-oci-candidate-v1",
        "source_commit": source,
        "image_digest": manifests[0]["digest"],
        "config_digest": tested_config,
        "archive_sha256": archive_sha256,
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


GRYPE_VERSION = "0.122.1"
GRYPE_LINUX_AMD64_SHA256 = "322a7839c1c9f6c1b6ac0aa6b61a7d94139b7f24780b82a05b63caab56d4286b"
ALLOWED_SEVERITY = {"critical", "high", "medium", "low", "negligible"}


def validate_report(record, report, started_at, now):
    descriptor = report["descriptor"]
    if (descriptor.get("name"), descriptor.get("version")) != ("grype", GRYPE_VERSION):
        raise ValueError("unexpected Grype version")
    status = descriptor["db"]["status"]
    if status.get("valid") is not True or status.get("error") or not status.get("schemaVersion"):
        raise ValueError("Grype database is unavailable or invalid")
    updated = datetime.fromisoformat(status["built"])
    scanned = datetime.fromisoformat(descriptor["timestamp"])
    # Grype timestamps may be truncated to whole seconds.
    if not updated <= scanned <= now or scanned < started_at.replace(microsecond=0):
        raise ValueError("Grype timestamps do not identify the current scan")
    if now - updated > timedelta(hours=24):
        raise ValueError("Grype database is stale")
    source = report["source"]
    target = source["target"]
    if source.get("type") != "image" or (target.get("manifestDigest"), target.get("imageID")) != (
        record["image_digest"], record["config_digest"]
    ):
        raise ValueError("Grype report does not identify this exact OCI manifest/config")
    configuration = descriptor["configuration"]
    if (configuration["only-fixed"] is not False or configuration["only-notfixed"] is not False
            or configuration["ignore-wontfix"] != "" or configuration["ignore"] not in (None, [])):
        raise ValueError("Grype configuration suppresses candidate findings")
    if any(configuration[field] not in (None, []) for field in ("exclude", "vex-documents", "vex-add")):
        raise ValueError("Grype configuration excludes candidate evidence")
    if configuration["include-matcher-suppressions"] is not True:
        raise ValueError("Grype did not report internal matcher suppressions")
    matches = report["matches"]
    if not isinstance(matches, list) or report.get("ignoredMatches", []) != []:
        raise ValueError("Grype findings are incomplete or include suppressed matches")
    counts = dict.fromkeys(sorted(ALLOWED_SEVERITY), 0)
    for match in matches:
        severity = match["vulnerability"]["severity"].lower()
        if severity not in counts:
            raise ValueError("Grype reported an unrecognized or unrated severity")
        counts[severity] += 1
    if counts["critical"] or counts["high"]:
        raise ValueError("Grype reported High or Critical findings (no automated exceptions)")
    return {"scanner": f"grype/{GRYPE_VERSION}", "database_updated_at": status["built"],
            "scanned_at": descriptor["timestamp"], "findings": counts}


def scan(record, archive, executable, cache, report_path):
    if record["archive_sha256"] != file_digest(archive):
        raise ValueError("staged OCI archive differs from the verified bytes")
    started_at = datetime.now(UTC)
    # Use a minimal environment/config; do not inherit VEX, ignore, proxy, or
    # credentials. The caller must stage the verified binary and fresh DB.
    env = {
        "HOME": os.environ["HOME"], "PATH": os.defpath,
        "GRYPE_CHECK_FOR_APP_UPDATE": "false", "GRYPE_DB_AUTO_UPDATE": "false",
        "GRYPE_DB_CACHE_DIR": str(cache.resolve()), "GRYPE_TIMESTAMP": "true",
    }
    with tempfile.TemporaryDirectory() as work:
        staged_grype = Path(work) / "grype"
        stage_file(executable, staged_grype, 128 << 20, executable=True)
        if file_digest(staged_grype) != GRYPE_LINUX_AMD64_SHA256:
            raise ValueError("Grype binary hash differs from the verified Linux AMD64 build")
        config = Path(work) / "grype.yaml"
        config.write_text("match-upstream-kernel-headers: true\ninclude-matcher-suppressions: true\n", encoding="utf-8")
        with report_path.open("xb") as output:
            result = subprocess.run(
                [str(staged_grype), "--config", str(config), "oci-archive:" + str(archive.resolve()), "-o", "json"],
                env=env, stdout=output, stderr=subprocess.DEVNULL, check=False, timeout=600,
            )
    if result.returncode:
        # Keep raw stderr out of release logs: it may disclose candidate inventory or local paths.
        raise ValueError(f"Grype execution failed (exit status {result.returncode})")
    if record["archive_sha256"] != file_digest(archive):
        raise ValueError("staged OCI archive changed during the scan")
    evaluation = validate_report(record, read_evidence(report_path), started_at, datetime.now(UTC))
    return {**evaluation, "report_sha256": file_digest(report_path)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", required=True, type=Path)
    parser.add_argument("--tested-config", required=True)
    parser.add_argument("--source", required=True)
    parser.add_argument("--sbom", type=Path, help="optional untrusted inventory for diagnostic comparison only")
    parser.add_argument("--grype", type=Path)
    parser.add_argument("--database-cache", type=Path)
    parser.add_argument("--report-out", type=Path)
    args = parser.parse_args()
    scanner_options = (args.grype, args.database_cache, args.report_out)
    if any(scanner_options) and not all(scanner_options):
        parser.error("--grype, --database-cache and --report-out are required together")
    try:
        with tempfile.TemporaryDirectory() as work:
            staged = Path(work) / "candidate.tar"
            stage_file(args.archive, staged, MAX_ARCHIVE_BYTES)
            record = candidate(staged, args.source, args.tested_config)
            record["promotion_allowed"] = False
            if args.sbom is not None:
                # The supplied inventory is explicitly non-authoritative; its
                # package list is not an input to Grype.
                record["unverified_external_inventory"] = inventory(record, read_evidence(args.sbom))
            if args.grype is not None:
                record["vulnerability_scan"] = scan(record, staged, *scanner_options)
        print(json.dumps(record, sort_keys=True))
    except (OSError, ValueError, tarfile.TarError, KeyError, TypeError, AttributeError, EOFError,
            subprocess.TimeoutExpired) as error:
        parser.exit(2, f"OCI candidate verification blocked: {error}\n")


if __name__ == "__main__":
    main()
