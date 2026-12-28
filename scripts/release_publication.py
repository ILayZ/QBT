"""Reconcile a tag release with any prior publication before writing its draft."""

import argparse
import json
import os
import re
import subprocess
import sys

DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
SOURCE = re.compile(r"[0-9a-f]{40}")
VERSION = re.compile(r"v[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?")
SINGLE_IMAGE = {
    "application/vnd.docker.distribution.manifest.v2+json",
    "application/vnd.oci.image.manifest.v1+json",
}


class PublicationError(Exception):
    """Stop unless remote state clearly permits this step."""


def command(*args, deadline=60):
    return subprocess.run(args, capture_output=True, text=True, timeout=deadline, check=False)


def checked(label, *args, deadline=60):
    result = command(*args, deadline=deadline)
    if result.returncode:
        # Keep remote CLI output out of logs: a transport error can include secrets.
        raise PublicationError(f"{label} failed; inspect authentication, connectivity and run state")
    return result.stdout


def require_digest(value):
    if not isinstance(value, str) or not DIGEST.fullmatch(value):
        raise PublicationError("expected a SHA-256 registry digest")
    return value


def check_release(repo, version, source):
    # Keep one JSON array per page. This uses the existing gh pagination and
    # jq interface without requiring the newer --slurp support on the runner.
    lines = checked(
        "list releases", "gh", "api", "--paginate", f"repos/{repo}/releases?per_page=100",
        "--jq", "if type == \"array\" then [.[] | .tag_name] | @json else error(\"expected array\") end",
    ).splitlines()
    if not lines:
        raise PublicationError("empty GitHub release list response")
    for line in lines:
        tags = json.loads(line)
        if not isinstance(tags, list) or not all(isinstance(tag, str) for tag in tags):
            raise PublicationError("unexpected GitHub release list")
        if version in tags:
            raise PublicationError("a draft or published release exists; refusing to replace its artifacts")
    actual = checked("resolve source tag", "gh", "api", f"repos/{repo}/commits/tags/{version}", "--jq", ".sha").strip()
    if actual != source:
        raise PublicationError("the tag does not resolve to the queued source commit")


def remote_digest(ref, *, allow_missing=False):
    result = command("docker", "buildx", "imagetools", "inspect", ref,
                     "--format", "{{json .Manifest}}")
    if result.returncode:
        # Only the resolver's exact, reference-qualified absence is actionable.
        # Generic authentication, TLS, timeout, or registry errors are not absence.
        missing = {
            f"ERROR: {ref}: not found",
            f"ERROR: reference {ref} not found: not found",
        }
        if allow_missing and result.stderr.strip() in missing and not result.stdout.strip():
            return None
        raise PublicationError("registry lookup failed; refusing to push or continue")
    descriptor = json.loads(result.stdout)
    if not isinstance(descriptor, dict) or descriptor.get("mediaType") not in SINGLE_IMAGE:
        raise PublicationError("expected a single-platform image descriptor")
    return require_digest(descriptor.get("digest"))


def check_config(image, digest, expected_id):
    ref = f"{image}@{digest}"
    manifest = json.loads(checked("read immutable manifest", "docker", "buildx", "imagetools", "inspect",
                                  ref, "--raw"))
    if (not isinstance(manifest, dict) or manifest.get("schemaVersion") != 2
            or not isinstance(manifest.get("config"), dict)
            or not isinstance(manifest.get("layers"), list) or "manifests" in manifest):
        raise PublicationError("unexpected single-platform image manifest")
    if require_digest(manifest["config"].get("digest")) != expected_id:
        raise PublicationError("the version tag identifies a different image; refusing to overwrite it")


def publish_or_reuse(repo, image, version, source, archive, expected_image_id):
    tag = f"{image}:{version}"
    checked("load tested image", "docker", "load", "--input", archive, deadline=600)
    local = json.loads(checked("inspect tested image", "docker", "image", "inspect", tag, "--format", "{{json .}}"))
    if not isinstance(local, dict) or not isinstance(local.get("Config"), dict):
        raise PublicationError("unexpected tested image config")
    labels = local["Config"].get("Labels")
    if not isinstance(labels, dict) or labels.get("org.opencontainers.image.revision") != source:
        raise PublicationError("the tested image does not identify the queued source commit")
    image_id = require_digest(local.get("Id"))
    if image_id != expected_image_id:
        raise PublicationError("loaded image config differs from the smoke-tested image")
    # Loading the archive can take minutes. Revalidate GitHub only after it
    # returns, then check registry absence immediately before a first push.
    check_release(repo, version, source)
    found = remote_digest(tag, allow_missing=True)
    if found is not None:
        check_config(image, found, image_id)
        print(f"Reusing previously published image: {image}@{found}", file=sys.stderr)
        return found

    # Docker's final response records the manifest digest of the push. Read back
    # the tag and the immutable manifest before attesting anything.
    pushed = checked("push version image", "docker", "push", tag, deadline=900)
    digests = re.findall(r"(?m)^[^\n]*\bdigest: (sha256:[0-9a-f]{64})\s+size: [0-9]+\s*$", pushed)
    if len(digests) != 1:
        raise PublicationError("push did not report one manifest digest; stop and inspect before retrying")
    if remote_digest(tag) != digests[0]:
        raise PublicationError("registry tag differs from the pushed manifest digest")
    check_config(image, digests[0], image_id)
    return digests[0]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("step", choices=("check-release", "image", "verify"))
    parser.add_argument("--archive")
    parser.add_argument("--expected-image-id")
    parser.add_argument("--digest")
    args = parser.parse_args()
    version = os.environ.get("VERSION", "")
    source = os.environ.get("GITHUB_SHA", "")
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    image = os.environ.get("IMAGE", "")
    if (not VERSION.fullmatch(version) or not SOURCE.fullmatch(source)
            or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo)
            or image != f"ghcr.io/{repo.split('/')[0].lower()}/qbt-platform"):
        parser.error("invalid release coordinates")
    try:
        # Recheck at every transition. Failed reads must not turn into writes.
        check_release(repo, version, source)
        if args.step == "image":
            if not args.archive or not args.expected_image_id:
                parser.error("--archive and --expected-image-id are required for image publication")
            expected = require_digest(args.expected_image_id)
            print(publish_or_reuse(repo, image, version, source, args.archive, expected))
        elif args.step == "verify":
            if remote_digest(f"{image}:{version}") != require_digest(args.digest):
                raise PublicationError("registry tag moved since verification; refusing to create the release")
    except (OSError, ValueError, subprocess.TimeoutExpired, PublicationError) as exc:
        # Do not log child output or timeouts' argv; keep a stable action message.
        message = "release preflight received an invalid or unavailable response"
        if isinstance(exc, PublicationError):
            message = str(exc)
        parser.exit(1, f"Error: {message}\n")


if __name__ == "__main__":
    main()
