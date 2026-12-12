import copy
import io
import unittest
from contextlib import redirect_stderr
from datetime import datetime, timezone
from unittest.mock import patch
from urllib.error import HTTPError

from collect_pr_ci_observation import WORKFLOW, collect, main, paginated

BASE, HEAD = "a" * 40, "b" * 40
ARGS = dict(repo="ILayZ/QBT", pr=380, base=BASE, head=HEAD,
            now=datetime(2026, 12, 12, 0, 0, tzinfo=timezone.utc))
REPO = {"id": 123, "full_name": "ILayZ/QBT"}
HEAD_REF = {"sha": HEAD, "repo": REPO, "ref": "feature"}
BASE_REF = {"sha": BASE, "repo": REPO, "ref": "develop"}
PR = {"id": 20, "number": 380, "base": BASE_REF, "head": HEAD_REF, "changed_files": 1}
RUN = {"id": 30, "run_attempt": 2, "path": WORKFLOW, "event": "pull_request",
       "repository": REPO, "head_repository": REPO, "head_sha": HEAD,
       "created_at": "2026-12-11T23:10:00Z", "pull_requests": [PR]}


def job(identifier, name):
    return {"id": identifier, "run_id": 30, "run_attempt": 2, "head_sha": HEAD, "name": name,
            "status": "completed", "conclusion": "success", "completed_at": "2026-12-11T23:59:00Z"}


def setup():
    jobs = [job(i, name) for i, name in enumerate(("Python lint", "Build & Test", "Supply chain", "E2E Smoke Test"), 1)]
    data = {
        "git/ref/heads/develop": {"ref": "refs/heads/develop", "object": {"type": "commit", "sha": BASE}},
        "pulls/380": PR, "pulls/380/files": [{"filename": "apps/web/app.js", "status": "modified"}],
        "actions/workflows/ci.yml/runs": {"total_count": 1, "workflow_runs": [RUN]},
        "actions/runs/30": RUN, "actions/runs/30/attempts/2/jobs": {"total_count": len(jobs), "jobs": jobs},
    }
    return copy.deepcopy(data)


class ObserveTest(unittest.TestCase):
    def observe(self, data, **kwargs):
        calls = []

        def get(endpoint, **params):
            calls.append((endpoint, params))
            return data[endpoint]

        result = collect(get, **{**ARGS, **kwargs})
        return result, calls

    def test_exact_workflow_attempt_success_never_claims_tested_sha(self):
        result, calls = self.observe(setup())
        self.assertEqual(result["summary"]["observed_success"], 4)
        self.assertEqual(result["run"], {"id": 30, "attempt": 2, "path": WORKFLOW})
        self.assertEqual(result["sha_binding"], "github_reported_pr_head_only")
        self.assertIsNone(result["tested_sha"])
        self.assertIn(("actions/workflows/ci.yml/runs",
                       {"event": "pull_request", "head_sha": HEAD, "page": 1, "per_page": 100}), calls)
        self.assertEqual(sum(endpoint == "pulls/380" for endpoint, _ in calls), 2)

    def test_no_fallback_to_old_base_or_unrelated_workflow(self):
        for changed in ("base", "event", "pr", "path"):
            with self.subTest(changed=changed):
                data = setup()
                run = copy.deepcopy(data["actions/runs/30"])
                if changed == "base":
                    run["pull_requests"][0]["base"] = {**BASE_REF, "sha": "c" * 40}
                elif changed == "event":
                    run["event"] = "push"
                elif changed == "pr":
                    run["pull_requests"][0]["number"] = 382
                else:
                    run["path"] = ".github/workflows/other.yml"
                data["actions/workflows/ci.yml/runs"]["workflow_runs"] = [run]
                result, calls = self.observe(data)
                self.assertIsNone(result["run"])
                self.assertEqual(result["summary"]["missing"], 4)
                self.assertTrue(all("/jobs" not in name for name, _ in calls))

    def test_latest_run_selected_even_when_an_older_run_is_listed_first(self):
        data = setup()
        historical = {**data["actions/runs/30"], "id": 29, "created_at": "2026-12-11T22:00:00Z"}
        series = data["actions/workflows/ci.yml/runs"]
        series["workflow_runs"].insert(0, historical)
        series["total_count"] = 2
        report, calls = self.observe(data)
        self.assertEqual(report["run"]["id"], 30)
        self.assertTrue(all("/runs/29/" not in endpoint for endpoint, _ in calls))

    def test_jobs_distinguish_pending_from_missing_failed_and_skipped(self):
        data = setup()
        jobs = data["actions/runs/30/attempts/2/jobs"]["jobs"]
        jobs[0].update(status="queued", conclusion=None, completed_at=None)
        jobs[1].update(conclusion="failure")
        jobs[2].update(conclusion="skipped")
        jobs[3]["completed_at"] = "2026-12-10T23:59:00Z"
        result, _ = self.observe(data)
        for state in ("pending", "failed", "skipped", "stale"):
            self.assertEqual(result["summary"][state], 1)
        self.assertEqual(result["summary"]["observed_success"], 0)

    def test_partial_rerun_does_not_credit_unsupplied_or_carried_over_jobs(self):
        for carried in (False, True):
            with self.subTest(carried=carried):
                data = setup()
                rows = data["actions/runs/30/attempts/2/jobs"]
                if carried:
                    rows["jobs"][0]["run_attempt"] = 1
                else:
                    rows["jobs"].pop(0)
                    rows["total_count"] -= 1
                result, _ = self.observe(data)
                requirement = result["requirements"][0]
                self.assertEqual(requirement["status"], "missing")
                self.assertIsNone(requirement["job"])
                self.assertEqual(requirement["missing_reason"],
                                 "earlier_attempt_only" if carried else "not_listed_in_latest_attempt")
                self.assertEqual(result["summary"]["observed_success"], 3)

    def test_other_run_and_attempt_are_rejected_and_latest_run_cannot_change(self):
        data = setup()
        data["actions/runs/30/attempts/2/jobs"]["jobs"][0]["run_attempt"] = 3
        with self.assertRaisesRegex(ValueError, "different run, attempt or head"):
            self.observe(data)
        data = setup()
        data["actions/runs/30"] = {**data["actions/runs/30"], "run_attempt": 3}
        with self.assertRaisesRegex(ValueError, "workflow changed"):
            self.observe(data)

    def test_rename_checks_both_old_and_new_paths(self):
        data = setup()
        data["pulls/380/files"] = [
            {"filename": "docs/demo.md", "previous_filename": "apps/platform/auth.py", "status": "renamed"},
        ]
        result, _ = self.observe(data)
        self.assertEqual(result["risk"], "high")
        self.assertEqual(result["changed_paths"], ["apps/platform/auth.py", "docs/demo.md"])

    def test_detect_moved_head_and_incomplete_file_list(self):
        data = setup()
        with self.assertRaisesRegex(ValueError, "base or head changed"):
            self.observe(data, head="c" * 40)
        data["pulls/380"]["changed_files"] = 2
        with self.assertRaisesRegex(ValueError, "incomplete or duplicate PR file set"):
            self.observe(data)

    def test_rejects_stale_base_even_when_pr_and_run_agree(self):
        data = setup()
        data["git/ref/heads/develop"]["object"]["sha"] = "c" * 40
        with self.assertRaisesRegex(ValueError, "target branch moved"):
            self.observe(data)

    def test_rejects_base_moving_during_collection(self):
        data = setup()
        ref = "git/ref/heads/develop"
        reads = iter((data[ref], {**data[ref], "object": {"type": "commit", "sha": "c" * 40}}))
        with self.assertRaisesRegex(ValueError, "target branch moved"):
            collect(lambda endpoint, **_: next(reads) if endpoint == ref else data[endpoint], **ARGS)

    def test_http_diagnostics_do_not_include_headers_url_or_body(self):
        args = ["--repo", ARGS["repo"], "--pr", str(ARGS["pr"]), "--base", BASE, "--head", HEAD]
        for code in (403, 404, 502):
            with self.subTest(code=code), patch("collect_pr_ci_observation.build_opener") as opener:
                opener.return_value.open.side_effect = HTTPError(
                    "https://example.test/hidden", code, "hidden", {}, io.BytesIO(b"hidden"),
                )
                err = io.StringIO()
                with redirect_stderr(err):
                    self.assertEqual(main(args), 2)
                self.assertIn(f"HTTP {code} at pulls/380", err.getvalue())
                self.assertNotIn("hidden", err.getvalue())

    def test_pagination_refuses_truncation(self):
        def get(_endpoint, *, page, per_page):
            return {"total_count": 101, "jobs": list(range(per_page)) if page == 1 else [100]}

        self.assertEqual(paginated(get, "jobs", "jobs", max_items=1000), list(range(101)))
        with self.assertRaisesRegex(ValueError, "incomplete"):
            paginated(lambda *a, **k: {"total_count": 101, "jobs": [1]}, "jobs", "jobs", max_items=1000)


if __name__ == "__main__":
    unittest.main()
