"""Cross-check a QBT Exact Repeat manifest against retained release image evidence."""

from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import re
from pathlib import Path
from sys import platform

IMAGE = re.compile(r"ghcr\.io/[a-z0-9][a-z0-9-]*/qbt-platform@sha256:[a-f0-9]{64}")
SHA256 = re.compile(r"[0-9a-f]{64}")
XXH3 = re.compile(r"[0-9a-f]{32}")
CHECKSUMS = re.compile(
    rb"([0-9a-f]{64})  /usr/local/bin/qbt\n# xxh3-128 ([0-9a-f]{32})  /usr/local/bin/qbt\n"
)


MAX_CLI_BYTES = 256 * 1024 * 1024


class XXH128Hash(ctypes.Structure):
    """Match the libxxhash XXH128_hash_t ABI."""

    _fields_ = [("low64", ctypes.c_uint64), ("high64", ctypes.c_uint64)]


def xxh3_128(raw: bytes) -> str:
    if platform != "linux":
        raise ValueError("the identity checker requires Linux and a trusted libxxhash.so.0")
    try:
        # Use the system loader only, never a library from the historical image.
        function = ctypes.CDLL("libxxhash.so.0").XXH3_128bits
    except (OSError, AttributeError):
        raise ValueError("install a trusted system libxxhash.so.0 with XXH3 support") from None
    function.argtypes = (ctypes.c_char_p, ctypes.c_size_t)
    function.restype = XXH128Hash
    digest = function(raw, len(raw))
    return f"{digest.high64:016x}{digest.low64:016x}"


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
    required = {"version", "executable_xxh3_128", "spec"}
    portfolio_fields = required | {"kind", "legs"}
    run_fields = required | {"bars_xxh3_128", "windows", "optimize", "dataset_metadata"}
    if "kind" in manifest:
        if (
            manifest.keys() != portfolio_fields
            or manifest["kind"] != "portfolio"
            or "bars_xxh3_128" in manifest
            or not isinstance(manifest.get("legs"), list)
            or not manifest["legs"]
        ):
            raise ValueError("expected a QBT portfolio replay manifest with legs")
        for leg in manifest["legs"]:
            if (
                not isinstance(leg, dict)
                or not {"symbol", "bars_xxh3_128"} <= leg.keys() <= {"symbol", "bars_xxh3_128", "quote_currency"}
                or not isinstance(leg["symbol"], str)
                or not isinstance(leg["bars_xxh3_128"], str)
                or not XXH3.fullmatch(leg["bars_xxh3_128"])
                or (leg.get("quote_currency") is not None and not isinstance(leg["quote_currency"], str))
            ):
                raise ValueError("invalid portfolio leg in replay manifest")
    elif (
        not manifest.keys() <= run_fields
        or not isinstance(manifest.get("bars_xxh3_128"), str)
        or not XXH3.fullmatch(manifest["bars_xxh3_128"])
    ):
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
    if not SHA256.fullmatch(args.expected_platform_checksums_sha256):
        raise ValueError("expected a lowercase SHA-256 from the trusted checksum-file record")
    manifest = read_limited(args.manifest, 16 * 1024 * 1024)
    if hashlib.sha256(manifest).hexdigest() != args.expected_manifest_sha256:
        raise ValueError("replay manifest bytes differ from the archived SHA-256")
    fingerprint = executable_fingerprint(manifest)
    if read_limited(args.platform_image, 512) != (args.expected_image + "\n").encode("ascii"):
        raise ValueError("release image file does not match the recorded immutable reference")
    checksums = read_limited(args.platform_checksums, 512)
    if hashlib.sha256(checksums).hexdigest() != args.expected_platform_checksums_sha256:
        raise ValueError("release checksum file differs from the trusted recorded SHA-256")
    match = CHECKSUMS.fullmatch(checksums)
    if match is None:
        raise ValueError("expected one SHA-256 and one xxh3-128 entry for /usr/local/bin/qbt")
    cli_sha256, cli_xxh3 = (group.decode("ascii") for group in match.groups())
    if cli_xxh3 != fingerprint:
        raise ValueError("release does not match the original replay executable fingerprint")
    cli = read_limited(args.extracted_cli, MAX_CLI_BYTES)
    if hashlib.sha256(cli).hexdigest() != cli_sha256:
        raise ValueError("extracted CLI bytes differ from the release checksum")
    if xxh3_128(cli) != fingerprint:
        raise ValueError("extracted CLI xxh3-128 differs from the replay manifest")
    return {
        "status": "identity_matched",
        "image": args.expected_image,
        "manifest_sha256": args.expected_manifest_sha256,
        "platform_checksums_sha256": args.expected_platform_checksums_sha256,
        "cli_sha256": cli_sha256,
        "cli_xxh3_128": cli_xxh3,
        "replay_executed": False,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--expected-image", required=True)
    parser.add_argument("--expected-manifest-sha256", required=True)
    parser.add_argument("--expected-platform-checksums-sha256", required=True)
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
