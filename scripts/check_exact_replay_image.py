"""Cross-check a QBT Exact Repeat manifest against retained release image evidence."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from pathlib import Path

IMAGE = re.compile(r"ghcr\.io/[a-z0-9][a-z0-9-]*/qbt-platform@sha256:[a-f0-9]{64}")
SHA256 = re.compile(r"[0-9a-f]{64}")
XXH3 = re.compile(r"[0-9a-f]{32}")
CHECKSUMS = re.compile(
    rb"([0-9a-f]{64})  /usr/local/bin/qbt\n# xxh3-128 ([0-9a-f]{32})  /usr/local/bin/qbt\n"
)


def read_limited(path: Path, limit: int) -> bytes:
    with path.open("rb") as stream:
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("evidence file exceeds the supported size")
    return raw


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key in replay manifest")
        result[key] = value
    return result


def no_constant(_):
    raise ValueError("non-JSON constant in replay manifest")


def executable_fingerprint(raw: bytes) -> str:
    manifest = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object, parse_constant=no_constant)
    if (
        not isinstance(manifest, dict)
        or type(manifest.get("version")) is not int
        or manifest["version"] != 1
        or not isinstance(manifest.get("spec"), dict)
    ):
        raise ValueError("expected a version-1 QBT replay manifest")
    if "kind" in manifest:
        if (
            manifest["kind"] != "portfolio"
            or "bars_xxh3_128" in manifest
            or not isinstance(manifest.get("legs"), list)
            or not manifest["legs"]
        ):
            raise ValueError("expected a QBT portfolio replay manifest with legs")
    elif not isinstance(manifest.get("bars_xxh3_128"), str) or not XXH3.fullmatch(manifest["bars_xxh3_128"]):
        raise ValueError("expected a QBT run replay manifest with a dataset fingerprint")
    fingerprint = manifest.get("executable_xxh3_128")
    if not isinstance(fingerprint, str) or not XXH3.fullmatch(fingerprint):
        raise ValueError("replay manifest lacks an exact executable fingerprint")
    return fingerprint


def verify(args):
    if not IMAGE.fullmatch(args.expected_image):
        raise ValueError("expected an immutable QBT platform image reference, not a tag")
    if not SHA256.fullmatch(args.expected_manifest_sha256):
        raise ValueError("expected a lowercase SHA-256 for the archived replay manifest")
    manifest = read_limited(args.manifest, 16 * 1024 * 1024)
    if hashlib.sha256(manifest).hexdigest() != args.expected_manifest_sha256:
        raise ValueError("replay manifest bytes differ from the archived SHA-256")
    fingerprint = executable_fingerprint(manifest)
    if read_limited(args.platform_image, 512) != (args.expected_image + "\n").encode("ascii"):
        raise ValueError("release image file does not match the recorded immutable reference")
    match = CHECKSUMS.fullmatch(read_limited(args.platform_checksums, 512))
    if match is None:
        raise ValueError("expected one SHA-256 and one xxh3-128 entry for /usr/local/bin/qbt")
    cli_sha256, cli_xxh3 = (group.decode("ascii") for group in match.groups())
    if cli_xxh3 != fingerprint:
        raise ValueError("release does not match the original replay executable fingerprint")
    with args.extracted_cli.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != cli_sha256:
            raise ValueError("extracted CLI bytes differ from the release checksum")
    return {
        "status": "identity_matched",
        "image": args.expected_image,
        "manifest_sha256": args.expected_manifest_sha256,
        "cli_sha256": cli_sha256,
        "cli_xxh3_128": cli_xxh3,
        "replay_executed": False,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--expected-image", required=True)
    parser.add_argument("--expected-manifest-sha256", required=True)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--platform-image", type=Path, required=True)
    parser.add_argument("--platform-checksums", type=Path, required=True)
    parser.add_argument("--extracted-cli", type=Path, required=True)
    args = parser.parse_args()
    try:
        evidence = verify(args)
    except OSError:
        parser.exit(1, "BLOCKED: required local evidence or historical CLI is missing or unreadable\n")
    except (UnicodeError, json.JSONDecodeError, RecursionError):
        parser.exit(1, "BLOCKED: replay manifest is not readable JSON\n")
    except ValueError as exc:
        parser.exit(1, f"BLOCKED: {exc}\n")
    print(json.dumps(evidence, sort_keys=True))


if __name__ == "__main__":
    main()
