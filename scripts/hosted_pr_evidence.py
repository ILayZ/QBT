"""Produce advisory evidence from a trusted workflow_run checkout, never from PR artifacts."""
import hashlib
import os
import re
import sys
from datetime import datetime, timezone
from http.client import HTTPException
from pathlib import Path

from acceptance_observation import observe as observe_replay
from check_pr_evidence import SHA, SNAPSHOT, build, canonical, expect, identity, strict_load, text
from collect_pr_ci_observation import (
    WORKFLOW,
    collect,
    github_getter,
    paginated,
    pr_identity,
    require_current_base,
    select_latest,
)
from pr_evidence_gate import blocked_gate, contributor_ids, policy_reviews, reviewer_ids, verdict

# Match the required steps in the trusted CI definition, not arbitrary job names.
TEST_STEPS = {
    "Python lint": ("Check Python", "Test PR evidence tools offline", "Test offline agent replay"),
    "Supply chain": ("Check Rust dependencies", "Check workflow pins and lock coverage",
                     "Audit locked Python dependencies"),
    "Build & Test": ("Build", "Run tests", "Compare private engine states with the Decimal reference",
                     "Save CLI for E2E"),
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


def collect_hosted(get, *, event, repo, expected_ci_blob_sha, observer_sha, now,
                   allowed_reviewers=frozenset(), gate_blocker=None):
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
    if observation["risk"] == "docs":
        return None, None, observation, None
    selected = observation["run"]
    expect(selected is not None and (selected["id"], selected["attempt"]) == (run["id"], run["run_attempt"]),
           "event is not the latest matching CI attempt, or no runtime jobs apply")
    tested = set()
    for row in observation["requirements"]:
        if row["job"] is not None and row["job"]["conclusion"] not in (None, "skipped"):
            j = row["job"]
            tested.add(checked_out(j, raw_jobs[j["job_id"]]["steps"]))
    expect(len(tested) == 1, "no single verified merge checkout was observed")
    tested_sha = tested.pop()
    commit = get(f"git/commits/{tested_sha}")
    expect(commit["sha"] == tested_sha and [p["sha"] for p in commit["parents"]] == [base, head],
           "tested checkout is not the exact base/head merge commit")
    for sha in (base, tested_sha):
        expect(get(f"contents/{WORKFLOW}", ref=sha)["sha"] == expected_ci_blob_sha,
               "CI workflow differs from the trusted observer revision")

    # Review bodies never enter the raw observation. Only a scoped disposition in
    # a submitted, eligible review can contribute to the separate gate verdict.
    live_pr = get(f"pulls/{pr}")
    expect(live_pr["state"] == "open" and
           (live_pr["base"]["sha"], live_pr["head"]["sha"]) == (base, head),
           "PR closed or changed during evidence collection")
    require_current_base(get, live_pr["base"]["ref"], base)
    excluded_reviewers = set()
    if gate_blocker is None and allowed_reviewers and observation["risk"] == "high":
        try:
            commits = paginated(get, f"pulls/{pr}/commits", None, max_items=250)
            excluded_reviewers = contributor_ids(live_pr, commits, head)
        except (ValueError, KeyError, TypeError):
            gate_blocker = "contributor-attribution"
    review_rows = paginated(get, f"pulls/{pr}/reviews", None, max_items=1000)
    reviews = project_reviews(review_rows, head)
    bound = pr_identity(live_pr, repo, pr, base, head)
    latest = select_latest(get, pr, base, head, bound)
    expect(latest is not None and (latest["id"], latest["run_attempt"], latest["status"])
           == (run["id"], run["run_attempt"], "completed"), "CI run or attempt changed during evidence collection")
    if gate_blocker is None and allowed_reviewers and observation["risk"] == "high":
        recent_reviews = paginated(get, f"pulls/{pr}/reviews", None, max_items=1000)
        expect(policy_reviews(review_rows, allowed_reviewers, excluded_reviewers)
               == policy_reviews(recent_reviews, allowed_reviewers, excluded_reviewers),
               "review or exception changed during evidence collection")
    latest_pr = get(f"pulls/{pr}")
    expect(latest_pr["state"] == "open" and pr_identity(latest_pr, repo, pr, base, head) == bound,
           "PR closed or changed during evidence collection")
    require_current_base(get, bound[2], base)
    checks = [
        {"id": j["job_id"], "workflow": WORKFLOW, "name": j["name"], "app": "github-actions",
         "tested_sha": None if j["conclusion"] in (None, "skipped") else tested_sha,
         "conclusion": j["conclusion"], "completed_at": j["completed_at"],
         "artifact_id": None, "artifact_sha256": None}
        for row in observation["requirements"]
        if (j := row["job"]) is not None
    ]
    snapshot = {"schema": SNAPSHOT, "repository": repo, "pull_request": pr, "base_sha": base, "head_sha": head,
                "tested_sha": tested_sha, "changed_paths": observation["changed_paths"], "checks": checks,
                "collected_at": observation["collected_at"]}
    report = build(snapshot, repo=repo, pr=pr, base=base, head=head, tested=tested_sha, now=now)
    if gate_blocker is not None:
        gate = blocked_gate(report, blockers=[gate_blocker], now=now)
    else:
        try:
            gate = verdict(report, reviews=review_rows, excluded_ids=excluded_reviewers,
                           allowed_ids=allowed_reviewers, now=now)
        except ValueError:
            gate = blocked_gate(report, blockers=["gate-evaluation-error"], now=now)
    return snapshot, report, observation, {
        "schema": "qbt.hosted-ci-provenance.v1", "observer_sha": observer_sha, "workflow_blob": expected_ci_blob_sha,
        "source_run": run["id"], "source_attempt": run["run_attempt"], "source_workflow_id": run["workflow_id"],
        "tested_sha": tested_sha, "reviews": reviews,
        "tool_versions": {
            "observer_python": sys.version.split()[0],
            "test_tools": {"status": "not_observed", "reason": "GitHub step metadata does not report tool versions"},
        },
        "baseline_regression": {"status": "not_run", "reason": "no independently reviewed baseline was provided"},
        "exceptions_applied": gate["exceptions_applied"],
        "gate": gate,
    }


def project_reviews(reviews, head):
    return [
        {"review_id": row["id"], "reviewer": row["user"]["login"], "reviewer_id": row["user"]["id"],
         "state": row["state"], "commit_sha": row["commit_id"], "submitted_at": row["submitted_at"]}
        for row in reviews
        if row.get("commit_id") == head and row.get("submitted_at") and row.get("user")
        and text(row["user"]["login"])
    ]


def event_hint(event):
    """Identifiers only; never retain unvalidated event strings."""
    run = event.get("workflow_run") if isinstance(event, dict) else None
    run = run if isinstance(run, dict) else {}
    prs = run.get("pull_requests")
    pr = prs[0] if isinstance(prs, list) and len(prs) == 1 and isinstance(prs[0], dict) else {}
    head = run.get("head_sha")

    def positive(value):
        return value if type(value) is int and 0 < value < 2**63 else None

    return {"source_run": positive(run.get("id")), "source_attempt": positive(run.get("run_attempt")),
            "head_sha": head if isinstance(head, str) and SHA.fullmatch(head) else None,
            "pull_request": positive(pr.get("number"))}


def source_label(hint):
    pr, run, attempt, head = (hint[k] for k in ("pull_request", "source_run", "source_attempt", "head_sha"))
    return f"PR #{pr or 'unknown'} · source run {run or 'unknown'}/{attempt or 'unknown'} · {head or 'unknown head'}"


def summarize(line):
    print(line)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        try:
            with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a", encoding="utf-8") as output:
                print(line, file=output)
        except OSError:
            print("Step summary unavailable.", file=sys.stderr)


def replay_only(directory):
    path = directory / "verification-evidence.json"
    if not path.exists():
        return 0
    repo = os.environ["GITHUB_REPOSITORY"]
    report = strict_load(path)
    expect(repo.lower() == "ilayz/qbt" and report["repository"] == repo, "wrong replay repository")
    replay = observe_replay(github_getter(repo), report, workflow_blob, datetime.now(timezone.utc),
                            os.environ["QBT_OBSERVER_SHA"])
    with (directory / "public-replay-observation.json").open("x", encoding="utf-8") as output:
        output.write(canonical(replay))
    summary = f"RES-04 public replay {replay['status']} (independent=false)"
    if "reason" in replay:
        summary += f" [{replay['reason']}]"
    summarize(summary)
    return 0


def main():
    directory = Path(sys.argv[1])
    if sys.argv[2:] == ["--replay-only"]:
        return replay_only(directory)
    try:
        # The workflow supplies a fresh, private mktemp directory. Never overwrite an existing bundle.
        directory.mkdir(mode=0o700, exist_ok=True)
        expect(not directory.is_symlink() and not any(directory.iterdir()), "output directory must be empty")
    except (OSError, ValueError):
        print("RES-03 advisory: cannot prepare evidence output directory.", file=sys.stderr)
        return 2

    hint = event_hint(None)
    phase = "event"
    try:
        repo = os.environ["GITHUB_REPOSITORY"]
        event = strict_load(Path(os.environ["GITHUB_EVENT_PATH"]))
        hint = event_hint(event)
        sha = os.environ["QBT_OBSERVER_SHA"]
        expect(repo.lower() == "ilayz/qbt", "observer is scoped to the public QBT repository")
        # No Actions token, credential, cache, artifact download or raw API data in the observer.
        getter = github_getter(repo)

        def get(endpoint, **params):
            nonlocal phase
            if endpoint.startswith("actions/"):
                phase = "actions_metadata"
            elif endpoint.startswith("pulls/"):
                phase = "pull_request_metadata"
            elif endpoint.startswith("contents/"):
                phase = "workflow_definition"
            else:
                phase = "git_identity"
            return getter(endpoint, **params)

        try:
            allowed = reviewer_ids(os.environ.get("QBT_EVIDENCE_REVIEWER_IDS", ""))
            config_blocker = None
        except ValueError:
            allowed = frozenset()
            config_blocker = "reviewer-config"

        phase = "local_workflow"
        snapshot, report, observation, provenance = collect_hosted(
            get, event=event, repo=repo, expected_ci_blob_sha=workflow_blob(Path(WORKFLOW)),
            observer_sha=sha, now=datetime.now(timezone.utc),
            allowed_reviewers=allowed, gate_blocker=config_blocker,
        )
    except (OSError, HTTPException, ValueError, KeyError, TypeError, AttributeError) as exc:
        # Only fixed codes and numeric/hash identifiers are retained, never exception contents.
        code = ("transport_error" if isinstance(exc, (OSError, HTTPException))
                else "invalid_or_unavailable_metadata")
        if phase == "local_workflow" and isinstance(exc, OSError):
            code = "local_io"
        (directory / "unavailable.json").write_text(canonical({
            "schema": "qbt.hosted-ci-unavailable.v1", **hint, "phase": phase, "reason": code,
        }), encoding="utf-8")
        summary = "gate blocked; evidence unavailable; see retained diagnostic."
    else:
        if snapshot is None:
            output = (("not-applicable", {
                "schema": "qbt.hosted-ci-not-applicable.v1", **hint,
                "repository": repo, "base_sha": observation["base_sha"],
                "changed_paths": observation["changed_paths"], "tested_sha": None,
                "reason": "only root or docs-directory Markdown changed",
            }),)
            summary = "gate not applicable (documentation only)."
        else:
            output = (("trusted-snapshot", snapshot), ("verification-evidence", report),
                      ("github-pr-observation", observation), ("provenance", provenance))
            gate = provenance["gate"]
            summary = ", ".join(f"{count} {state}" for state, count in observation["summary"].items() if count)
            summary += f"; gate {gate['verdict']}"
            if gate["blockers"]:
                summary += " (" + ", ".join(gate["blockers"]) + ")"
        for name, value in output:
            (directory / f"{name}.json").write_text(canonical(value), encoding="utf-8")
    line = f"RES-03 advisory ({source_label(hint)}): {summary}"
    summarize(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
