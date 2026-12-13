"""Build and validate advisory PR verification evidence from a trusted CI snapshot."""
import argparse
import json
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

MAX_BYTES = 2 * 1024 * 1024
MAX_AGE = timedelta(hours=24)
SCHEMA = "qbt.pr-verification-evidence.v1"
SNAPSHOT = "qbt.trusted-ci-snapshot.v1"
SHA = re.compile(r"[0-9a-f]{40}")
DIGEST = re.compile(r"[0-9a-f]{64}")
REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
CONCLUSIONS = {
    "success", "failure", "skipped", "cancelled", "neutral", "timed_out", "action_required",
    "stale", "startup_failure",
}
PYTHON = ("python-lint", ".github/workflows/ci.yml", "Python lint")
BUILD = ("build-test", ".github/workflows/ci.yml", "Build & Test")
SUPPLY = ("supply-chain", ".github/workflows/ci.yml", "Supply chain")
E2E = ("e2e", ".github/workflows/ci.yml", "E2E Smoke Test")


def expect(condition, message):
    if not condition:
        raise ValueError(message)


def object_keys(value, keys, label):
    expect(isinstance(value, dict) and value.keys() == set(keys.split()), f"invalid {label} fields")


def text(value):
    return isinstance(value, str) and 0 < len(value) <= 512 and all(c.isprintable() for c in value)


def stamp(raw):
    expect(isinstance(raw, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", raw),
           "timestamps must be whole-second UTC")
    return datetime.fromisoformat(raw[:-1] + "+00:00")


def strict_load(path):
    def pairs(items):
        result = dict(items)
        expect(len(result) == len(items), "duplicate JSON key")
        return result

    def reject_constant(_value):
        raise ValueError("nonfinite JSON value")

    with path.open("rb") as stream:
        raw = stream.read(MAX_BYTES + 1)
    expect(len(raw) <= MAX_BYTES, "input exceeds 2 MiB")
    return json.loads(raw.decode("utf-8"), object_pairs_hook=pairs, parse_constant=reject_constant)


def identity(repo, pr, base, head, tested):
    expect(isinstance(repo, str) and REPO.fullmatch(repo), "invalid repository")
    expect(type(pr) is int and pr > 0, "invalid PR number")
    expect(all(isinstance(sha, str) and SHA.fullmatch(sha) for sha in (base, head, tested)), "invalid commit SHA")


def policy(paths):
    def requires_e2e(path):
        filename = path.rsplit("/", 1)[-1].lower()
        directories = path.split("/")[:-1]
        return (
            path.startswith(("crates/", "apps/agents/", "apps/platform/", "apps/web/", "apps/mcp/",
                             "sdk/", "apps/cli/", ".github/workflows/"))
            or path.endswith((".rs", ".sql"))
            or any(part in {"migration", "migrations"} for part in directories)
            or path in {"Cargo.lock", "Cargo.toml", ".dockerignore"}
            or filename.startswith("dockerfile.")
            or filename == "dockerfile" or filename.endswith(".dockerfile")
            or filename.startswith(("compose", "docker-compose")) and filename.endswith((".yaml", ".yml"))
        )

    # Changes to the trust implementation also require the stronger review tier.
    evidence_controls = {
        "scripts/acceptance_freeze.py",
        "scripts/acceptance_replay.py",
        "scripts/acceptance_pilot.py", "scripts/test_acceptance_pilot.py",
        "scripts/acceptance_procedural.py", "scripts/test_acceptance_procedural.py",
        "scripts/acceptance_observation.py", "scripts/test_acceptance_observation.py",
        "scripts/test_acceptance_replay.py",
        "scripts/test_acceptance_freeze.py", "docs/independent-acceptance.md",
        "scripts/check_pr_evidence.py", "scripts/collect_pr_ci_observation.py",
        "scripts/hosted_pr_evidence.py", "scripts/pr_evidence_gate.py",
        "docs/examples/pr-evidence/verification-evidence.schema.json",
    }
    high = any(requires_e2e(p) or p in evidence_controls or p.startswith("verification/acceptance/") for p in paths)
    docs = all(p.endswith(".md") and (p.startswith("docs/") or "/" not in p) for p in paths)
    if high:
        return "high", (PYTHON, BUILD, SUPPLY, E2E)
    if docs:
        return "docs", ()
    return "standard", (PYTHON, BUILD, SUPPLY)


def build(snapshot, *, repo, pr, base, head, tested, now):
    """Normalize trusted, externally collected CI facts; never consume candidate-supplied facts."""
    identity(repo, pr, base, head, tested)
    object_keys(
        snapshot, "schema repository pull_request base_sha head_sha tested_sha collected_at changed_paths checks",
        "snapshot",
    )
    expect(snapshot["schema"] == SNAPSHOT, "unsupported trusted snapshot schema")
    expect(
        snapshot["repository"] == repo and type(snapshot["pull_request"]) is int and snapshot["pull_request"] == pr
        and (snapshot["base_sha"], snapshot["head_sha"], snapshot["tested_sha"]) == (base, head, tested),
        "snapshot does not match the independently expected PR and commits",
    )
    collected = stamp(snapshot["collected_at"])
    expect(now - MAX_AGE <= collected <= now, "snapshot is stale or in the future")
    paths = snapshot["changed_paths"]
    expect(isinstance(paths, list) and 0 < len(paths) <= 3000 and all(
        text(p) and "\\" not in p and not {".", "..", ""}.intersection(p.split("/")) for p in paths
    ) and len(set(paths)) == len(paths), "invalid, incomplete or duplicate changed paths")
    risk, requirements = policy(paths)
    rows = snapshot["checks"]
    expect(isinstance(rows, list) and len(rows) <= 1000, "invalid checks list")
    by_key, ids = {}, set()
    for row in rows:
        object_keys(
            row, "id workflow name app tested_sha conclusion completed_at artifact_id artifact_sha256", "check",
        )
        expect(type(row["id"]) is int and row["id"] > 0 and row["id"] not in ids, "invalid or duplicate check ID")
        ids.add(row["id"])
        expect(all(text(row[k]) for k in ("workflow", "name", "app")), "invalid check source")
        outcome = row["conclusion"]
        unmeasured = row["tested_sha"] is None and (outcome is None or outcome == "skipped")
        expect(row["app"] == "github-actions" and (row["tested_sha"] == tested or unmeasured),
               "untrusted app or wrong check SHA")
        if outcome is None:
            expect(row["completed_at"] is None, "pending check has a completion time")
        else:
            expect(isinstance(outcome, str) and outcome in CONCLUSIONS, "invalid conclusion")
            expect(stamp(row["completed_at"]) <= collected, "check completed after snapshot")
        artifact = row["artifact_id"]
        digest = row["artifact_sha256"]
        expect((artifact is None and digest is None) or (
            not unmeasured and type(artifact) is int and artifact > 0
            and isinstance(digest, str) and DIGEST.fullmatch(digest)
        ), "invalid artifact identity/digest")
        key = (row["workflow"], row["name"])
        expect(key not in by_key, "ambiguous duplicate workflow/job; collect the latest attempt only")
        by_key[key] = row
    results = []
    for req, workflow, name in requirements:
        row = by_key.get((workflow, name))
        if row is None:
            results.append({"id": req, "status": "missing", "reason": "required check absent", "check": None})
            continue
        outcome = row["conclusion"]
        if outcome is None:
            status, reason = "pending", "check has not completed"
        elif stamp(row["completed_at"]) < now - MAX_AGE:
            status, reason = "stale", "check is older than 24 hours"
        elif outcome == "success":
            status, reason = "verified", None
        else:
            status, reason = ("skipped" if outcome == "skipped" else "failed"), outcome
        results.append({"id": req, "status": status, "reason": reason, "check": row})
    if not requirements:
        results.append({"id": "runtime-ci", "status": "not_applicable",
                        "reason": "only root or docs-directory Markdown changed", "check": None})
    return {
        "schema": SCHEMA, "repository": repo, "pull_request": pr, "base_sha": base, "head_sha": head,
        "tested_sha": tested, "collected_at": snapshot["collected_at"], "risk": risk, "requirements": results,
        "summary": {
            status: sum(row["status"] == status for row in results)
            for status in ("verified", "missing", "pending", "skipped", "failed", "stale", "not_applicable")
        },
    }


def canonical(value):
    return json.dumps(value, sort_keys=True, indent=2, allow_nan=False) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trusted-snapshot", type=Path, required=True)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--pr", type=int, required=True)
    for flag in ("base", "head", "tested"):
        parser.add_argument("--" + flag, required=True)
    parser.add_argument("--verify", type=Path, help="compare a manifest with independently rebuilt evidence")
    args = parser.parse_args(argv)
    try:
        evidence = build(
            strict_load(args.trusted_snapshot), repo=args.repo, pr=args.pr, base=args.base, head=args.head,
            tested=args.tested, now=datetime.now(timezone.utc),
        )
        if args.verify:
            expect(canonical(strict_load(args.verify)) == canonical(evidence), "manifest differs from trusted evidence")
        print(canonical(evidence), end="")
        return int(any(evidence["summary"][k] for k in ("missing", "pending", "skipped", "failed", "stale")))
    except (OSError, ValueError, RecursionError) as exc:
        print(f"Invalid evidence: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
