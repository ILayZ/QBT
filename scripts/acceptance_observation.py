"""Join public replay metadata to an already verified RES-03 merge, without reading artifacts."""

from http.client import HTTPException
from pathlib import Path

from check_pr_evidence import DIGEST, expect, stamp
from collect_pr_ci_observation import bind_job, paginated, pr_identity, require_current_base, run_matches

WORKFLOW = ".github/workflows/acceptance-replay.yml"
RUNS = "actions/workflows/acceptance-replay.yml/runs"


def observe(get, report, workflow_blob, now):
    context = {k: report[k] for k in ("repository", "pull_request", "base_sha", "head_sha", "tested_sha")}
    result = dict(schema="qbt.public-replay-observation.v1", **context, independent=False, status="unavailable")
    try:
        return result | collect(get, context, workflow_blob, now)
    except (OSError, HTTPException, ValueError, KeyError, TypeError, AttributeError):
        # Never include raw API errors or invalidate otherwise useful RES-03 evidence.
        return result


def collect(get, context, workflow_blob, now):
    pr = context["pull_request"]
    base, head, tested = (context[key] for key in ("base_sha", "head_sha", "tested_sha"))
    bound = pr_identity(get(f"pulls/{pr}"), context["repository"], pr, base, head)

    def latest():
        runs = paginated(get, RUNS, "workflow_runs", max_items=100, event="pull_request", head_sha=head)
        matching = [r for r in runs if run_matches(r, pr, base, head, bound, workflow=WORKFLOW)]
        return max(matching, key=lambda r: (stamp(r["created_at"]), r["id"]), default=None)

    run = latest()
    if run is None:
        return {"status": "not_observed"}
    rid, attempt = run["id"], run["run_attempt"]
    expect(all(type(x) is int and x > 0 for x in (rid, attempt)), "invalid run identity")
    info = {"run_id": rid, "attempt": attempt}
    if run["status"] != "completed":
        return dict(info, status="pending")
    if run["conclusion"] != "success":
        return dict(info, status="unsuccessful")
    trusted = workflow_blob(Path(WORKFLOW))
    if any(get(f"contents/{WORKFLOW}", ref=ref)["sha"] != trusted for ref in (base, tested)):
        return dict(info, status="workflow_changed")
    root = f"actions/runs/{rid}"
    jobs = paginated(get, f"{root}/attempts/{attempt}/jobs", "jobs", max_items=10)
    expect(len(jobs) == 2 and {j["name"] for j in jobs} == {"register", "replay"}, "unexpected replay jobs")
    expect(len({j["id"] for j in jobs}) == 2, "duplicate job")
    for job in jobs:
        row = bind_job(job, run_id=rid, attempt=attempt, head=head, now=now)
        if row["status"] != "observed_success":
            return dict(info, status=row["status"])
        if job["name"] == "replay":
            steps = [s for s in job["steps"] if s["name"].startswith("Replay pinned candidate ")]
            expect(
                len(steps) == 1
                and steps[0]["name"] == f"Replay pinned candidate {tested} and seeded control"
                and steps[0]["status"] == "completed"
                and steps[0]["conclusion"] == "success",
                "wrong checkout",
            )
    rows = paginated(get, f"{root}/artifacts", "artifacts", max_items=100)
    artifacts = {}
    for name in ("registration", "public-replay"):
        matches = [r for r in rows if r["name"] == f"{name}-{attempt}"]
        expect(len(matches) == 1, "missing or ambiguous replay artifact")
        item = matches[0]
        expect(item["expired"] is False and type(item["id"]) is int and item["id"] > 0, "invalid artifact")
        expect(item["workflow_run"]["id"] == rid and item["workflow_run"]["head_sha"] == head, "wrong origin")
        algorithm, digest = item["digest"].split(":")
        expect(algorithm == "sha256" and DIGEST.fullmatch(digest), "invalid artifact digest")
        artifacts[name] = {"id": item["id"], "sha256": digest}
    expect(len({a["id"] for a in artifacts.values()}) == 2, "duplicate artifact")
    expect(latest() == run, "replay changed")
    expect(pr_identity(get(f"pulls/{pr}"), context["repository"], pr, base, head) == bound, "changed PR")
    require_current_base(get, bound[2], base)
    return dict(info, status="observed_success", artifacts=artifacts)
