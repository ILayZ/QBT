"""Collect read-only GitHub Actions observations for an exact QBT pull request."""
import argparse
import json
import os
import sys
from datetime import datetime, timezone
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

from check_pr_evidence import CONCLUSIONS, MAX_AGE, canonical, expect, identity, policy, stamp, text

API = "https://api.github.com"
WORKFLOW = ".github/workflows/ci.yml"
MAX_RESPONSE = 16 * 1024 * 1024
PAGE = 100
PENDING = {"in_progress", "queued", "waiting", "pending", "requested"}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def github_getter(repo, token=None):
    """Fixed-origin GET only; never use URLs, redirects or proxies from responses."""
    opener = build_opener(NoRedirect())
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "qbt-pr-observation",
               "X-GitHub-Api-Version": "2022-11-28"}
    if token:
        headers["Authorization"] = "Bearer " + token

    def get(path, **params):
        query = ("?" + urlencode(params)) if params else ""
        try:
            endpoint = f"{API}/repos/{repo}" + (f"/{path}" if path else "")
            with opener.open(Request(f"{endpoint}{query}", headers=headers), timeout=15) as result:
                data = result.read(MAX_RESPONSE + 1)
        except HTTPError as exc:
            # Show only the status and local endpoint, never headers, query, or body.
            raise ValueError(f"GitHub HTTP {exc.code} at {path}") from None
        expect(len(data) <= MAX_RESPONSE, "GitHub API response exceeds size limit")
        return json.loads(data)

    return get


def paginated(get, endpoint, key, *, max_items, **params):
    rows = []
    total = None
    for page in range(1, max_items // PAGE + 2):
        response = get(endpoint, per_page=PAGE, page=page, **params)
        part = response[key] if key else response
        expect(isinstance(part, list) and len(part) <= PAGE, "invalid pagination response")
        if key:
            reported = response["total_count"]
            expect(type(reported) is int and 0 <= reported <= max_items, "GitHub result limit exceeded")
            expect(total in (None, reported), "GitHub pagination changed during collection")
            total = reported
        rows.extend(part)
        expect(len(rows) <= max_items, "GitHub result limit exceeded")
        if len(part) < PAGE or (key and len(rows) == total):
            expect(not key or len(rows) == total, "incomplete GitHub result set")
            return rows
    raise ValueError("incomplete GitHub pagination")


def pr_identity(value, repo, pr, base, head):
    expect(value["number"] == pr and value["base"]["repo"]["full_name"].lower() == repo.lower(),
           "wrong GitHub PR")
    expect((value["base"]["sha"], value["head"]["sha"]) == (base, head), "PR base or head changed")
    changed = value["changed_files"]
    expect(type(changed) is int and 0 < changed <= 3000, "PR changed-file count out of range")
    repo_id = value["base"]["repo"]["id"]
    expect(type(repo_id) is int and repo_id > 0, "invalid GitHub repository ID")
    base_ref = value["base"]["ref"]
    expect(text(base_ref) and not {".", "..", ""}.intersection(base_ref.split("/")), "invalid target branch")
    return (value["id"], repo_id, base_ref, value["head"]["repo"]["id"], changed)


def require_current_base(get, base_ref, base):
    branch = get(f"git/ref/heads/{quote(base_ref, safe='/')}")
    expect(branch["ref"] == f"refs/heads/{base_ref}" and branch["object"]["type"] == "commit",
           "invalid GitHub target branch response")
    expect(branch["object"]["sha"] == base, "target branch moved; refresh the PR and CI before observing")


def run_matches(run, pr, base, head, bound, *, workflow=WORKFLOW):
    pr_id, repo_id, base_ref, head_repo_id, _ = bound
    return (
        run["repository"]["id"] == repo_id and run["head_repository"]["id"] == head_repo_id
        and run["event"] == "pull_request" and run["path"] == workflow and run["head_sha"] == head
        and any(
            x["id"] == pr_id and x["number"] == pr and x["base"]["sha"] == base
            and x["base"]["repo"]["id"] == repo_id and x["base"]["ref"] == base_ref
            and x["head"]["sha"] == head and x["head"]["repo"]["id"] == head_repo_id
            for x in run["pull_requests"]
        )
    )


def bind_job(job, *, run_id, attempt, head, now):
    expect(job["run_id"] == run_id and job["run_attempt"] == attempt and job["head_sha"] == head,
           "job belongs to a different run, attempt or head")
    status, conclusion, completed = job["status"], job["conclusion"], job["completed_at"]
    expect(type(job["id"]) is int and job["id"] > 0 and text(job["name"]), "invalid job identity")
    if status in PENDING:
        expect(conclusion is None and completed is None, "pending job has completion metadata")
        state = "pending"
    else:
        expect(status == "completed" and conclusion in CONCLUSIONS, "invalid job completion metadata")
        finished = stamp(completed)
        expect(finished <= now, "job completed in the future")
        if now - finished > MAX_AGE:
            state = "stale"
        elif conclusion == "success":
            state = "observed_success"
        elif conclusion == "skipped":
            state = "skipped"
        else:
            state = "failed"
    return {"job_id": job["id"], "name": job["name"], "status": state,
            "conclusion": conclusion, "completed_at": completed}


def select_latest(get, pr, base, head, bound):
    runs = paginated(get, "actions/workflows/ci.yml/runs", "workflow_runs", max_items=999,
                     event="pull_request", head_sha=head)
    matching = [run for run in runs if run_matches(run, pr, base, head, bound)]
    return max(matching, key=lambda x: (stamp(x["created_at"]), x["id"]), default=None)


def collect(get, *, repo, pr, base, head, now=None):
    identity(repo, pr, base, head, head)
    pr_path = f"pulls/{pr}"
    bound = pr_identity(get(pr_path), repo, pr, base, head)
    require_current_base(get, bound[2], base)
    files = paginated(get, f"{pr_path}/files", None, max_items=3000)
    filenames = [row["filename"] for row in files]
    expect(len(filenames) == bound[-1] and len(set(filenames)) == len(filenames), "incomplete or duplicate PR file set")
    paths = set(filenames)
    for row in files:
        if row["status"] in {"renamed", "copied"}:
            paths.add(row["previous_filename"])
    expect(all(text(p) and "\\" not in p and not {".", "..", ""}.intersection(p.split("/")) for p in paths),
           "invalid PR path")
    tier, reqs = policy(sorted(paths))

    jobs, run_info, earlier_jobs = {}, None, set()
    latest = select_latest(get, pr, base, head, bound) if reqs else None
    if latest is not None:
        run_id, attempt = latest["id"], latest["run_attempt"]
        expect(type(run_id) is int and run_id > 0 and type(attempt) is int and attempt > 0,
               "invalid workflow run identity")
        # Use the explicit attempt endpoint, not the 'all' view or an earlier successful attempt.
        run_path = f"actions/runs/{run_id}"
        rows = paginated(get, f"{run_path}/attempts/{attempt}/jobs", "jobs", max_items=1000)
        observed_at = now or datetime.now(timezone.utc)
        ids = set()
        for row in rows:
            if type(row["run_attempt"]) is int and 0 < row["run_attempt"] < attempt:
                # A carry-over is not an observation of the latest attempt.
                bind_job(row, run_id=run_id, attempt=row["run_attempt"], head=head, now=observed_at)
                earlier_jobs.add(row["name"])
                continue
            job = bind_job(row, run_id=run_id, attempt=attempt, head=head, now=observed_at)
            expect(job["name"] not in jobs and job["job_id"] not in ids, "ambiguous GitHub job")
            jobs[job["name"]] = job
            ids.add(job["job_id"])
        again = get(run_path)
        newest = select_latest(get, pr, base, head, bound)
        expect(run_matches(again, pr, base, head, bound) and again["run_attempt"] == attempt
               and newest is not None and (newest["id"], newest["run_attempt"]) == (run_id, attempt),
               "workflow changed during collection")
        run_info = {"id": run_id, "attempt": attempt, "path": WORKFLOW}
    expect(pr_identity(get(pr_path), repo, pr, base, head) == bound, "PR changed during collection")
    require_current_base(get, bound[2], base)
    requirements = [
        {"id": req_id, "name": name, "status": jobs[name]["status"] if name in jobs else "missing",
         "job": jobs.get(name),
         "missing_reason": (None if name in jobs else "earlier_attempt_only" if name in earlier_jobs
                            else "not_listed_in_latest_attempt")}
        for req_id, workflow, name in reqs
        if workflow == WORKFLOW
    ]
    expect(len(requirements) == len(reqs), "an evidence requirement uses an unhandled workflow")
    collected_at = now or datetime.now(timezone.utc)
    return {
        "schema": "qbt.github-pr-observation.v1", "repository": repo, "pull_request": pr,
        "base_sha": base, "head_sha": head, "tested_sha": None,
        "sha_binding": "github_reported_pr_head_only",
        "collected_at": collected_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "risk": tier, "changed_paths": sorted(paths), "ci_definition_changed": WORKFLOW in paths,
        "run": run_info, "requirements": requirements,
        "summary": {
            state: sum(row["status"] == state for row in requirements)
            for state in ("observed_success", "missing", "pending", "skipped", "failed", "stale")
        },
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--pr", required=True, type=int)
    parser.add_argument("--base", required=True)
    parser.add_argument("--head", required=True)
    args = parser.parse_args(argv)
    try:
        identity(args.repo, args.pr, args.base, args.head, args.head)
        report = collect(
            github_getter(args.repo, os.environ.get("GH_TOKEN")), repo=args.repo, pr=args.pr,
            base=args.base, head=args.head,
        )
        print(canonical(report), end="")
        return int(any(row["status"] != "observed_success" for row in report["requirements"]))
    except (OSError, URLError, ValueError, KeyError, TypeError, AttributeError) as exc:
        # Do not log request/response bodies or token contents.
        message = str(exc) if type(exc) is ValueError else type(exc).__name__
        print(f"GitHub observation incomplete: {message}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
