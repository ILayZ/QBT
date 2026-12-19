"""Read-only exact-commit check gate for a protected release tag."""
import argparse
import json
import os
import re
import sys
from pathlib import Path

from collect_pr_ci_observation import github_getter, paginated

REQUIRED = {
    "ci.yml": {
        "Python lint": ("Check Python", "Rehearse release publication offline"),
        "Supply chain": ("Check Rust dependencies", "Audit locked Python dependencies"),
        "Build & Test": ("Run tests", "Save CLI for E2E"),
        "E2E Smoke Test": ("Run E2E script", "Verify paper-agent execution with disposable PostgreSQL"),
        "MCP range compatibility (Python 3.10)": ("Run MCP unit checks",),
        "MCP range compatibility (Python 3.12)": ("Run MCP unit checks",),
    },
    "compose.yml": {
        "Build and verify the local stack": (
            "Build Compose API image", "Verify paired PostgreSQL and RustFS restore",
            "Verify shared-mode Compose with separate database roles",
        ),
    },
}
EXCLUDED = {
    "paper-order-verification.yml": "Advisory TLC evidence; not a release requirement.",
    "kani-order-stage.yml": "Advisory Kani evidence; not a release requirement.",
}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def repository_matches(value, repo):
    return value["full_name"].lower() == repo.lower() and type(value["id"]) is int and value["id"] > 0


def completed_success(item):
    return item.get("status") == "completed" and item.get("conclusion") == "success"


def positive_id(value):
    return type(value) is int and value > 0


def exact_run(run, *, repo, repo_id, sha, branch, path, workflow_id, allowed_events):
    return (
        repository_matches(run["repository"], repo) and run["repository"]["id"] == repo_id
        and repository_matches(run["head_repository"], repo) and run["head_repository"]["id"] == repo_id
        and run["head_sha"] == sha and run["head_branch"] == branch
        and run["path"] in {path, f"{path}@{branch}", f"{path}@refs/heads/{branch}"}
        and run["workflow_id"] == workflow_id and run["event"] in allowed_events
    )


def gather(get, *, repo, sha, branch):
    """Prove each required check on the exact promoted commit; never accept a PR proxy."""
    require(re.fullmatch(r"[A-Za-z0-9._-]+/[A-Za-z0-9._-]+", repo), "invalid repository")
    require(re.fullmatch(r"[a-f0-9]{40}", sha), "invalid release SHA")
    require(branch and not branch.startswith("refs/"), "invalid default branch")
    repository = get("")
    require(repository_matches(repository, repo) and repository["default_branch"] == branch,
            "repository or default branch does not match")
    repo_id = repository["id"]
    workflows = {}
    rechecks = {}
    for filename, required_jobs in REQUIRED.items():
        path = f".github/workflows/{filename}"
        workflow = get(f"actions/workflows/{filename}")
        workflow_id = workflow["id"]
        require(positive_id(workflow_id) and workflow["path"] == path and workflow["state"] == "active",
                f"{filename}: required workflow missing or inactive")
        # A manual Compose run on the default branch covers its deliberate push path filter.
        allowed_events = {"push", "workflow_dispatch"} if filename == "compose.yml" else {"push"}
        endpoint = f"actions/workflows/{workflow_id}/runs"
        options = dict(repo=repo, repo_id=repo_id, sha=sha, branch=branch, path=path,
                       workflow_id=workflow_id, allowed_events=allowed_events)

        def newest(endpoint=endpoint, options=options, filename=filename):
            runs = paginated(get, endpoint, "workflow_runs", max_items=1000, branch=branch, head_sha=sha)
            matches = [r for r in runs if exact_run(r, **options)]
            require(matches, f"{filename}: no trusted default-branch run for exact SHA")
            require(all(positive_id(r["id"]) and positive_id(r["run_number"])
                        and positive_id(r["run_attempt"]) for r in matches),
                    f"{filename}: invalid run identity")
            require(len({r["run_number"] for r in matches}) == len(matches), f"{filename}: duplicate run number")
            return max(matches, key=lambda r: r["run_number"])

        run = newest()
        run_id, attempt = run["id"], run["run_attempt"]
        require(completed_success(run), f"{filename}: newest exact-SHA workflow run did not succeed")
        jobs = paginated(get, f"actions/runs/{run_id}/attempts/{attempt}/jobs", "jobs", max_items=500)
        verified = {}
        for name, step_names in required_jobs.items():
            matching = [job for job in jobs if job["name"] == name]
            require(len(matching) == 1, f"{filename}: missing or duplicate required job {name}")
            job = matching[0]
            # GitHub's Job schema makes run_attempt optional. Only this fixed,
            # attempt-scoped endpoint may prove an omitted field; explicit wrong
            # or null values still fail alongside run ID, head SHA and branch.
            require(positive_id(job["id"]) and job["run_id"] == run_id and job.get("run_attempt", attempt) == attempt
                    and job["head_branch"] == branch and job["head_sha"] == sha and completed_success(job),
                    f"{filename}: required job {name} has wrong identity or did not succeed")
            checkout = f"Assert checkout {sha}"
            checked = []
            for step_name in (checkout, *step_names):
                steps = [step for step in job["steps"] if step["name"] == step_name]
                require(len(steps) == 1 and completed_success(steps[0]) and positive_id(steps[0]["number"]),
                        f"{filename}: missing, skipped or failed step {step_name} in {name}")
                checked.append(steps[0]["number"])
            require(all(number > checked[0] for number in checked[1:]),
                    f"{filename}: checks ran before source verification in {name}")
            verified[name] = {"id": job["id"], "conclusion": "success", "verified_steps": [checkout, *step_names]}
        workflows[filename] = {"workflow_id": workflow_id, "run_id": run_id, "run_attempt": attempt,
                               "event": run["event"], "jobs": verified}
        rechecks[filename] = newest
    # Finish collecting both workflows before rechecking either identity.
    # GitHub does not expose an atomic cross-workflow snapshot.
    for filename, latest in rechecks.items():
        final = latest()
        evidence = workflows[filename]
        require((final["id"], final["run_attempt"]) == (evidence["run_id"], evidence["run_attempt"])
                and completed_success(final), f"{filename}: workflow evidence changed during collection")
    return {"schema": "qbt-release-ci-v1", "repository": repo, "repository_id": repo_id,
            "source_commit": sha, "default_branch": branch, "required": workflows,
            "not_applicable": EXCLUDED}


def bind(evidence, *, repo, sha, branch, release_run_id, release_attempt):
    require((evidence["schema"], evidence["repository"], evidence["source_commit"], evidence["default_branch"])
            == ("qbt-release-ci-v1", repo, sha, branch), "CI evidence does not match release coordinates")
    require((evidence["release_run_id"], evidence["release_run_attempt"]) == (release_run_id, release_attempt)
            and positive_id(release_run_id) and positive_id(release_attempt),
            "CI evidence is not from this release attempt; rerun all Release jobs")
    require(positive_id(evidence["repository_id"]), "invalid evidence repository ID")
    required = evidence["required"]
    require(set(required) == set(REQUIRED), "missing or unexpected required evidence workflow")
    require(evidence["not_applicable"] == EXCLUDED, "unexpected advisory evidence")
    for filename, jobs in REQUIRED.items():
        workflow = required[filename]
        require(all(positive_id(workflow[key]) for key in ("workflow_id", "run_id", "run_attempt")),
                f"{filename}: invalid evidence workflow identity")
        allowed = {"push", "workflow_dispatch"} if filename == "compose.yml" else {"push"}
        require(workflow["event"] in allowed, f"{filename}: unexpected evidence event")
        require(set(workflow["jobs"]) == set(jobs), f"{filename}: missing or unexpected evidence job")
        for job, steps in jobs.items():
            entry = workflow["jobs"][job]
            require(positive_id(entry["id"]) and entry["conclusion"] == "success"
                    and entry["verified_steps"] == [f"Assert checkout {sha}", *steps],
                    f"{filename}: required job {job} evidence is incomplete")



def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--sha", required=True)
    parser.add_argument("--branch", required=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--output", type=Path)
    mode.add_argument("--verify", type=Path)
    args = parser.parse_args()
    try:
        repo = args.repository
        require(re.fullmatch(r"[A-Za-z0-9._-]+/[A-Za-z0-9._-]+", repo), "invalid repository")
        run_id = int(os.environ["GITHUB_RUN_ID"])
        attempt = int(os.environ["GITHUB_RUN_ATTEMPT"])
        coords = dict(repo=repo, sha=args.sha, branch=args.branch)
        if args.verify:
            evidence = json.loads(args.verify.read_text(encoding="utf-8"))
            bind(evidence, **coords, release_run_id=run_id, release_attempt=attempt)
        else:
            token = os.environ.get("GH_TOKEN")
            require(token, "missing read-only GitHub token")
            evidence = gather(github_getter(repo, token), **coords)
            evidence.update(release_run_id=run_id, release_run_attempt=attempt)
            bind(evidence, **coords, release_run_id=run_id, release_attempt=attempt)
            args.output.write_text(json.dumps(evidence, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    except (ValueError, KeyError, TypeError, OSError) as exc:
        # Never include raw auth data, response payloads, or server error bodies.
        message = str(exc) if isinstance(exc, ValueError) and not isinstance(exc, json.JSONDecodeError) else None
        print(f"release CI gate blocked: {message or type(exc).__name__}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
