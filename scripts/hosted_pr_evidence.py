"""Produce advisory evidence from a trusted workflow_run checkout, never from PR artifacts."""
import hashlib
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

from check_pr_evidence import SHA, SNAPSHOT, build, canonical, expect, identity, strict_load, text
from collect_pr_ci_observation import WORKFLOW, collect, github_getter, paginated, require_current_base

# Match the required steps in the trusted CI definition, not arbitrary job names.
TEST_STEPS = {
    "Python lint": ("Check Python", "Test PR evidence tools offline", "Test offline agent replay"),
    "Supply chain": ("Check Rust dependencies", "Check workflow pins and lock coverage",
                     "Audit locked Python dependencies"),
    "Build & Test": ("Build", "Run tests", "Save CLI for E2E"),
    "E2E Smoke Test": ("Download CLI from Build & Test", "Run E2E script",
                      "Compare next-open reference with the built CLI",
                      "Verify paper-agent execution with disposable PostgreSQL",
                      "Verify API and worker against CLI artifacts"),
}
CHECKOUT = re.compile(r"Assert checkout ([a-f0-9]{40})")


def workflow_blob(path):
    raw = path.read_bytes()
    # Git object identity, not a cryptographic signature or trust in candidate-supplied bytes.
    return hashlib.sha1(f"blob {len(raw)}\0".encode() + raw, usedforsecurity=False).hexdigest()


def source_identity(event, repo):
    run = event["workflow_run"]
    expect(event["action"] == "completed" and run["status"] == "completed"
           and run["event"] == "pull_request" and run["path"] == WORKFLOW
           and event["repository"]["full_name"].lower() == repo.lower()
           and run["repository"]["id"] == event["repository"]["id"], "wrong workflow event")
    expect(all(type(run[k]) is int and run[k] > 0 for k in ("id", "run_attempt", "workflow_id")),
           "invalid source run identity")
    expect(len(run["pull_requests"]) == 1, "source run has no unique GitHub PR association")
    pr = run["pull_requests"][0]
    number, base, head = pr["number"], pr["base"]["sha"], pr["head"]["sha"]
    identity(repo, number, base, head, head)
    expect(pr["base"]["repo"]["id"] == event["repository"]["id"] and run["head_sha"] == head,
           "event PR identity disagrees with source run")
    return run, number, base, head


def checked_out(observed_job, steps):
    """Use the step identity and conclusion reported by GitHub; do not read logs."""
    matches = [(step, CHECKOUT.fullmatch(step["name"])) for step in steps]
    matches = [(step, m) for step, m in matches if m]
    expect(len(matches) == 1, "required job has no unique checkout assertion")
    step, match = matches[0]
    expect(step["status"] == "completed" and step["conclusion"] == "success",
           "required job did not verify checkout")
    for name in TEST_STEPS[observed_job["name"]]:
        candidates = [s for s in steps if s["name"] == name]
        expect(len(candidates) == 1 and candidates[0]["number"] > step["number"],
               "required test step is absent, duplicated or before checkout verification")
        if observed_job["conclusion"] == "success":
            expect(candidates[0]["status"] == "completed" and candidates[0]["conclusion"] == "success",
                   "successful job did not run every required step")
    return match.group(1)


def collect_hosted(get, *, event, repo, trusted_blob, observer_sha, now):
    run, pr, base, head = source_identity(event, repo)
    expect(isinstance(observer_sha, str) and SHA.fullmatch(observer_sha), "invalid observer revision")
    source = get(f"actions/runs/{run['id']}")
    expect(all(source[k] == run[k] for k in ("id", "run_attempt", "workflow_id", "head_sha", "status", "conclusion")),
           "source run changed after the webhook")
    # Also authenticate the workflow ID against the repository workflow path.
    workflow = get(f"actions/workflows/{run['workflow_id']}")
    expect(workflow["id"] == run["workflow_id"] and workflow["path"] == WORKFLOW, "wrong origin workflow")
    job_path = f"actions/runs/{run['id']}/attempts/{run['run_attempt']}/jobs"
    raw_jobs = {}

    def record(endpoint, **params):
        value = get(endpoint, **params)
        if endpoint == job_path:
            for job in value["jobs"]:
                expect(job["id"] not in raw_jobs, "duplicate source job ID")
                raw_jobs[job["id"]] = job
        return value

    observation = collect(record, repo=repo, pr=pr, base=base, head=head, now=now)
    expect(not observation["ci_definition_changed"], "candidate changes the CI definition")
    selected = observation["run"]
    expect(selected is not None and (selected["id"], selected["attempt"]) == (run["id"], run["run_attempt"]),
           "event is not the latest matching CI attempt, or no runtime jobs apply")
    tested = set()
    for row in observation["requirements"]:
        if row["job"] is not None and row["status"] not in ("pending", "skipped"):
            j = row["job"]
            tested.add(checked_out(j, raw_jobs[j["job_id"]]["steps"]))
    expect(len(tested) == 1, "no single verified merge checkout was observed")
    tested_sha = tested.pop()
    commit = get(f"git/commits/{tested_sha}")
    expect(commit["sha"] == tested_sha and [p["sha"] for p in commit["parents"]] == [base, head],
           "tested checkout is not the exact base/head merge commit")
    for sha in (base, tested_sha):
        expect(get(f"contents/{WORKFLOW}", ref=sha)["sha"] == trusted_blob,
               "CI workflow differs from the trusted observer revision")

    # Retain GitHub-reported reviewer metadata but do not grant any approval authority.
    reviews = paginated_reviews(get, pr, head)
    live_pr = get(f"pulls/{pr}")
    expect(live_pr["state"] == "open" and
           (live_pr["base"]["sha"], live_pr["head"]["sha"]) == (base, head),
           "PR closed or changed during evidence collection")
    require_current_base(get, live_pr["base"]["ref"], base)
    live_run = get(f"actions/runs/{run['id']}")
    expect(live_run["run_attempt"] == run["run_attempt"] and live_run["status"] == "completed",
           "CI attempt changed during evidence collection")
    checks = [
        {"id": j["job_id"], "workflow": WORKFLOW, "name": j["name"], "app": "github-actions",
         "tested_sha": tested_sha, "conclusion": j["conclusion"], "completed_at": j["completed_at"],
         "artifact_id": None, "artifact_sha256": None}
        for row in observation["requirements"]
        if (j := row["job"]) is not None and row["status"] not in ("pending", "skipped")
    ]
    snapshot = {"schema": SNAPSHOT, "repository": repo, "pull_request": pr, "base_sha": base, "head_sha": head,
                "tested_sha": tested_sha, "changed_paths": observation["changed_paths"], "checks": checks,
                "collected_at": observation["collected_at"]}
    report = build(snapshot, repo=repo, pr=pr, base=base, head=head, tested=tested_sha, now=now)
    return snapshot, report, observation, {
        "schema": "qbt.hosted-ci-provenance.v1", "observer_sha": observer_sha, "workflow_blob": trusted_blob,
        "source_run": run["id"], "source_attempt": run["run_attempt"], "source_workflow_id": run["workflow_id"],
        "tested_sha": tested_sha, "reviews": reviews,
        "tool_versions": {
            "observer_python": sys.version.split()[0],
            "test_tools": {"status": "not_observed", "reason": "GitHub step metadata does not report tool versions"},
        },
        "baseline_regression": {"status": "not_run", "reason": "no independently reviewed baseline was provided"},
        "exceptions_applied": [],
    }


def paginated_reviews(get, pr, head):
    reviews = paginated(get, f"pulls/{pr}/reviews", None, max_items=1000)
    return [
        {"review_id": row["id"], "reviewer": row["user"]["login"], "reviewer_id": row["user"]["id"],
         "state": row["state"], "commit_sha": row["commit_id"], "submitted_at": row["submitted_at"]}
        for row in reviews
        if row.get("commit_id") == head and row.get("submitted_at") and row.get("user")
        and text(row["user"]["login"])
    ]


def main():
    directory = Path(sys.argv[1])
    directory.mkdir(mode=0o700, exist_ok=False)
    try:
        # No tokens or workflow payload values are interpolated into shell commands.
        repo = os.environ["GITHUB_REPOSITORY"]
        event = strict_load(Path(os.environ["GITHUB_EVENT_PATH"]))
        sha = os.environ["QBT_OBSERVER_SHA"]
        snapshot, report, observation, provenance = collect_hosted(
            github_getter(repo, os.environ["GH_TOKEN"]), event=event, repo=repo,
            trusted_blob=workflow_blob(Path(WORKFLOW)), observer_sha=sha, now=datetime.now(timezone.utc),
        )
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        # The unavailable receipt must never look like a verification manifest.
        reason = str(exc) if type(exc) is ValueError else type(exc).__name__
        (directory / "unavailable.json").write_text(canonical({
            "schema": "qbt.hosted-ci-unavailable.v1", "reason": reason,
        }), encoding="utf-8")
        summary = "RES-03 advisory: evidence unavailable; see retained diagnostic."
    else:
        for name, value in (("trusted-snapshot", snapshot), ("verification-evidence", report),
                            ("github-pr-observation", observation), ("provenance", provenance)):
            (directory / f"{name}.json").write_text(canonical(value), encoding="utf-8")
        summary = "RES-03 advisory: " + ", ".join(
            f"{count} {state}" for state, count in observation["summary"].items() if count
        )
    print(summary)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a", encoding="utf-8") as output:
            print(summary, file=output)


if __name__ == "__main__":
    main()
