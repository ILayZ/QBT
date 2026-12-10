"""Validate normalized offline evidence for QBT's final Linux image scan."""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
COMMIT = re.compile(r"[0-9a-f]{40}")
DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")
SCOPES = {"os", "language"}
BLOCKING = {"critical", "high"}
TRIAGE = {"medium", "low", "negligible"}
IDENTITY = ("scope", "advisory", "package", "version")
MAX_BYTES = 16 * 1024 * 1024


def exact(value, label, *fields):
    if not isinstance(value, dict) or set(value) != set(fields):
        raise ValueError(f"{label}: expected exactly {', '.join(fields)}")
    return value


def nonempty(value, label):
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise ValueError(f"{label}: expected nonempty, trimmed text")
    return value


def boolean(value, label):
    if type(value) is not bool:
        raise ValueError(f"{label}: expected boolean")
    return value


def instant(value, label):
    if not isinstance(value, str) or not DATE.fullmatch(value):
        raise ValueError(f"{label}: expected UTC YYYY-MM-DDTHH:MM:SSZ")
    return datetime.fromisoformat(value)


def objects(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON object key")
        result[key] = value
    return result


def read_evidence(path):
    with path.open("rb") as stream:
        raw = stream.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError("evidence exceeds local size limit")
    return json.loads(raw, object_pairs_hook=objects)


def identity(record, label):
    values = tuple(nonempty(record[key], f"{label}.{key}") for key in IDENTITY)
    if values[0] not in SCOPES:
        raise ValueError(f"{label}.scope: expected os or language")
    return values


def validate(evidence, digest, commit, maintainers, now):
    if not DIGEST.fullmatch(digest) or not COMMIT.fullmatch(commit):
        raise ValueError("expected lowercase sha256 image digest and full source commit SHA")
    scan = exact(
        evidence, "evidence", "schema", "image_digest", "source_commit", "scanner", "database",
        "scanned_at", "scopes", "findings", "exceptions",
    )
    if scan["schema"] != "qbt-image-scan-v1":
        raise ValueError("unsupported evidence schema")
    if scan["image_digest"] != digest or scan["source_commit"] != commit:
        raise ValueError("image digest or source commit does not match the release checklist")
    scanner = exact(scan["scanner"], "scanner", "name", "version")
    for field in ("name", "version"):
        nonempty(scanner[field], f"scanner.{field}")
    database = exact(scan["database"], "database", "version", "updated_at", "snapshot_ref")
    nonempty(database["version"], "database.version")
    if database["snapshot_ref"] is not None:
        nonempty(database["snapshot_ref"], "database.snapshot_ref")
    updated = instant(database["updated_at"], "database.updated_at")
    scanned = instant(scan["scanned_at"], "scanned_at")
    if not updated <= scanned <= now:
        raise ValueError("database update, scan and review times must be chronological")
    if now - updated > timedelta(hours=24):
        raise ValueError("advisory database is older than 24 hours")
    scopes = exact(scan["scopes"], "scopes", "os", "language")
    for name in sorted(SCOPES):
        scope = exact(scopes[name], f"scopes.{name}", "complete", "packages")
        if scope["complete"] is not True or type(scope["packages"]) is not int or scope["packages"] < 1:
            raise ValueError(f"{name} package coverage is incomplete or empty")

    if not isinstance(scan["findings"], list) or not isinstance(scan["exceptions"], list):
        raise ValueError("findings and exceptions must be explicit arrays")
    findings = {}
    for entry in scan["findings"]:
        finding = exact(entry, "finding", *IDENTITY, "severity", "actively_exploited", "remotely_reachable", "triage")
        key = identity(finding, "finding")
        if key in findings:
            raise ValueError("duplicate finding")
        severity = nonempty(finding["severity"], "finding.severity")
        if severity not in BLOCKING | TRIAGE:
            raise ValueError("unrecognized finding severity")
        boolean(finding["actively_exploited"], "finding.actively_exploited")
        boolean(finding["remotely_reachable"], "finding.remotely_reachable")
        if severity in TRIAGE:
            triage = exact(finding["triage"], "triage", "owner", "review_at")
            nonempty(triage["owner"], "triage.owner")
            instant(triage["review_at"], "triage.review_at")
        elif finding["triage"] is not None:
            raise ValueError("blocking findings require an exception, not triage")
        findings[key] = finding

    accepted = set()
    for entry in scan["exceptions"]:
        exception = exact(
            entry, "exception", *IDENTITY, "image_digest", "reachable", "mitigation", "mitigation_effective",
            "tracking_issue", "approver", "approved_at", "expires_at", "next_patched_release_at",
        )
        key = identity(exception, "exception")
        finding = findings.get(key)
        if key in accepted or finding is None or finding["severity"] not in BLOCKING:
            raise ValueError("duplicate or unmatched blocking exception")
        if exception["image_digest"] != digest:
            raise ValueError("exception is for a different image digest")
        reachable = boolean(exception["reachable"], "exception.reachable")
        mitigation = boolean(exception["mitigation_effective"], "exception.mitigation_effective")
        nonempty(exception["mitigation"], "exception.mitigation")
        nonempty(exception["tracking_issue"], "exception.tracking_issue")
        if (finding["actively_exploited"] or finding["remotely_reachable"]) and not mitigation:
            raise ValueError("active exploitation or remote reachability requires an effective mitigation")
        if finding["remotely_reachable"] and not reachable:
            raise ValueError("exception reachability conflicts with the scan evidence")
        approver = nonempty(exception["approver"], "exception.approver")
        if approver not in maintainers:
            raise ValueError("exception approver is not in the independently supplied maintainer list")
        approved = instant(exception["approved_at"], "exception.approved_at")
        expiry = instant(exception["expires_at"], "exception.expires_at")
        if not approved <= now < expiry <= approved + timedelta(days=30):
            raise ValueError("exception approval/expiry is inactive, expired, or outside the 30-day limit")
        if exception["next_patched_release_at"] is not None:
            patched = instant(exception["next_patched_release_at"], "exception.next_patched_release_at")
            if expiry > patched:
                raise ValueError("exception expires after the next patched release")
        accepted.add(key)

    for key, finding in findings.items():
        if finding["severity"] in BLOCKING and key not in accepted:
            raise ValueError(f"unexcepted blocking finding: {' '.join(key)!r}")
    return {
        "status": "ready_for_maintainer_review", "image_digest": digest, "source_commit": commit,
        "scanned_at": scan["scanned_at"], "database_updated_at": database["updated_at"],
        "findings": len(findings), "active_exceptions": len(accepted),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--evidence", type=Path, required=True)
    parser.add_argument("--image-digest", required=True, help="from the release checklist, not the scan")
    parser.add_argument("--source-commit", required=True, help="from the release checklist, not the scan")
    parser.add_argument("--maintainer", action="append", default=[], help="approved exception signer, repeatable")
    args = parser.parse_args()
    try:
        result = validate(
            read_evidence(args.evidence), args.image_digest, args.source_commit, set(args.maintainer), datetime.now(UTC)
        )
    except (OSError, ValueError, RecursionError, OverflowError) as error:
        print(f"image-scan-evidence: BLOCK: {error}", file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
