"""Offline regression and policy tests for the exact release check collector."""
import copy
import re
import unittest
from pathlib import Path

from release_ci_gate import EXCLUDED, REQUIRED, bind, gather

SHA = "1" * 40
OTHER = "2" * 40
REPO = "example/QBT"
BRANCH = "develop"
REPO_ID = 73


class FakeGitHub:
    def __init__(self):
        self.repository = {"full_name": REPO, "id": REPO_ID, "default_branch": BRANCH}
        self.workflow = {}
        self.runs = {}
        self.jobs = {}
        for workflow_id, (filename, required) in enumerate(REQUIRED.items(), 1):
            path = ".github/workflows/" + filename
            self.workflow[f"actions/workflows/{filename}"] = {"id": workflow_id, "path": path, "state": "active"}
            run_id, attempt = 100 + workflow_id, 3
            event = "workflow_dispatch" if filename == "compose.yml" else "push"
            self.runs[f"actions/workflows/{workflow_id}/runs"] = [
                {"id": run_id, "run_number": 14, "run_attempt": attempt, "event": event, "path": path,
                 "head_sha": SHA, "head_branch": BRANCH, "repository": copy.deepcopy(self.repository),
                 "head_repository": copy.deepcopy(self.repository), "workflow_id": workflow_id,
                 "status": "completed", "conclusion": "success"},
            ]
            self.jobs[f"actions/runs/{run_id}/attempts/{attempt}/jobs"] = []
            for n, (job, steps) in enumerate(required.items()):
                self.jobs[f"actions/runs/{run_id}/attempts/{attempt}/jobs"].append(
                    {"id": run_id * 100 + n, "name": job, "run_id": run_id, "run_attempt": attempt,
                     "head_sha": SHA, "head_branch": BRANCH, "status": "completed", "conclusion": "success",
                     "steps": [{"name": step, "number": k + 1, "status": "completed", "conclusion": "success"}
                               for k, step in enumerate((f"Assert checkout {SHA}", *steps))]},
                )

    def get(self, path, **params):
        if not path:
            return self.repository
        if path in self.workflow:
            return self.workflow[path]
        if path in self.runs:
            assert params["branch"] == BRANCH and params["head_sha"] == SHA
            rows = self.runs[path]
            return self.page(rows, "workflow_runs", **params)
        rows = self.jobs[path]
        return self.page(rows, "jobs", **params)

    @staticmethod
    def page(rows, key, *, page, per_page, **params):
        start = (page - 1) * per_page
        return {"total_count": len(rows), key: rows[start:start + per_page]}

    def collect(self):
        return gather(self.get, repo=REPO, sha=SHA, branch=BRANCH)


class ReleaseCIGateTests(unittest.TestCase):
    def setUp(self):
        self.github = FakeGitHub()
        self.ci_runs = self.github.runs["actions/workflows/1/runs"]
        self.ci_jobs = self.github.jobs["actions/runs/101/attempts/3/jobs"]
        self.compose_runs = self.github.runs["actions/workflows/2/runs"]
        self.compose_jobs = self.github.jobs["actions/runs/102/attempts/3/jobs"]

    def test_exact_completed_checks_produce_bound_evidence(self):
        evidence = self.github.collect()
        self.assertEqual(evidence["source_commit"], SHA)
        self.assertEqual(evidence["repository_id"], REPO_ID)
        self.assertEqual(evidence["required"]["ci.yml"]["run_attempt"], 3)
        self.assertEqual(evidence["required"]["compose.yml"]["event"], "workflow_dispatch")
        self.assertEqual(set(evidence["required"]), set(REQUIRED))
        self.assertEqual(evidence["not_applicable"], EXCLUDED)

    def test_path_may_restate_default_ref(self):
        for suffix in ("@develop", "@refs/heads/develop"):
            with self.subTest(suffix=suffix):
                self.ci_runs[0]["path"] = ".github/workflows/ci.yml" + suffix
                self.assertEqual(self.github.collect()["required"]["ci.yml"]["run_attempt"], 3)
        self.ci_runs[0]["path"] = ".github/workflows/ci.yml@refs/heads/other"
        with self.assertRaisesRegex(ValueError, "no trusted default-branch run"):
            self.github.collect()

    def test_scoped_jobs_endpoint_binds_omitted_but_not_null_attempt(self):
        del self.ci_jobs[0]["run_attempt"]
        self.assertEqual(self.github.collect()["required"]["ci.yml"]["run_attempt"], 3)
        self.ci_jobs[0]["run_attempt"] = None
        with self.assertRaisesRegex(ValueError, "wrong identity"):
            self.github.collect()

    def test_cross_workflow_change_blocks_final_snapshot(self):
        real_get = self.github.get

        def get(path, **params):
            if path == "actions/workflows/compose.yml":
                self.ci_runs[0].update(run_attempt=4, status="in_progress", conclusion=None)
            return real_get(path, **params)

        with self.assertRaisesRegex(ValueError, "ci.yml: workflow evidence changed"):
            gather(get, repo=REPO, sha=SHA, branch=BRANCH)

    def test_collection_spans_workflow_and_job_pages(self):
        self.ci_runs[:0] = [
            dict(self.ci_runs[0], id=200 + n, run_number=200 + n, head_sha=OTHER) for n in range(100)
        ]
        self.ci_jobs[:0] = [dict(self.ci_jobs[0], name=f"unrelated {n}") for n in range(100)]
        self.assertEqual(self.github.collect()["required"]["ci.yml"]["run_id"], 101)
        self.ci_jobs += [self.ci_jobs[0]] * 500
        with self.assertRaisesRegex(ValueError, "GitHub result limit exceeded"):
            self.github.collect()

    def test_publish_evidence_rejects_stale_release_attempt_or_incomplete_contract(self):
        evidence = self.github.collect() | {"release_run_id": 81, "release_run_attempt": 2}
        coordinates = dict(repo=REPO, sha=SHA, branch=BRANCH, release_run_id=81, release_attempt=2)
        bind(evidence, **coordinates)
        with self.assertRaisesRegex(ValueError, "release attempt"):
            bind(evidence, **(coordinates | {"release_attempt": 3}))
        for invalid in ("branch", "workflow", "job"):
            with self.subTest(invalid=invalid):
                changed = copy.deepcopy(evidence)
                if invalid == "branch":
                    changed["default_branch"] = "other"
                elif invalid == "workflow":
                    del changed["required"]["compose.yml"]
                else:
                    changed["required"]["ci.yml"]["jobs"]["Python lint"]["conclusion"] = "skipped"
                with self.assertRaises(ValueError):
                    bind(changed, **coordinates)

    def test_checked_in_workflow_job_and_step_contract(self):
        # Check the repository's canonical block-format jobs without a new YAML
        # dependency. A layout change to these trusted jobs must update this test.
        workflows = Path(__file__).resolve().parents[1] / ".github" / "workflows"
        checkout = "Assert checkout ${{ github.sha }}"
        for filename, required_jobs in REQUIRED.items():
            body = (workflows / filename).read_text(encoding="utf-8").split("\njobs:\n", 1)[1]
            actual = {}
            for block in re.split(r"(?m)^  [a-z0-9-]+:\s*$", body)[1:]:
                found = re.search(r"(?m)^    name: (.+)$", block)
                if found is None:
                    continue
                names = [found[1]]
                if "${{ matrix.python }}" in names[0]:
                    matrix = re.search(r"(?m)^        python: \[([^]]+)\]$", block)
                    self.assertIsNotNone(matrix)
                    versions = re.findall(r"'([0-9.]+)'", matrix[1])
                    names = [names[0].replace("${{ matrix.python }}", version) for version in versions]
                steps = re.findall(r"(?m)^      - name: (.+)$", block)
                for name in names:
                    self.assertNotIn(name, actual)
                    actual[name] = steps
            participating = {job for job, steps in actual.items() if checkout in steps}
            self.assertEqual(participating, set(required_jobs), filename)
            for job, expected_steps in required_jobs.items():
                with self.subTest(workflow=filename, job=job):
                    steps = actual[job]
                    self.assertEqual(steps.count(checkout), 1)
                    for step in expected_steps:
                        self.assertEqual(steps.count(step), 1, step)
                        self.assertLess(steps.index(checkout), steps.index(step), step)

    def test_latest_red_or_pending_run_cannot_reuse_old_success(self):
        for conclusion, status in (("failure", "completed"), (None, "in_progress")):
            with self.subTest(conclusion=conclusion):
                newer = dict(self.ci_runs[0], id=999, run_number=15, conclusion=conclusion, status=status)
                self.ci_runs.append(newer)
                with self.assertRaisesRegex(ValueError, "newest exact-SHA workflow run did not succeed"):
                    self.github.collect()
                self.ci_runs.pop()

    def test_fork_pr_branch_and_wrong_sha_are_not_evidence(self):
        for changes in ({"head_sha": OTHER}, {"head_branch": "work"}, {"event": "pull_request"},
                        {"head_repository": {"full_name": "other/QBT", "id": 733}}):
            with self.subTest(changes=changes):
                original = self.ci_runs[0]
                self.ci_runs[0] = dict(original, **changes)
                with self.assertRaisesRegex(ValueError, "no trusted default-branch run"):
                    self.github.collect()
                self.ci_runs[0] = original

    def test_required_jobs_fail_closed_for_missing_duplicates_skips_and_wrong_attempt(self):
        original = copy.deepcopy(self.ci_jobs)
        for changes in (None, {"conclusion": "skipped"}, {"conclusion": "failure"}, {"head_sha": OTHER},
                        {"run_attempt": 2}, {"run_id": 1100}):
            with self.subTest(changes=changes):
                self.ci_jobs[:] = copy.deepcopy(original)
                if changes is None:
                    self.ci_jobs.pop()
                else:
                    self.ci_jobs[-1].update(changes)
                with self.assertRaises(ValueError):
                    self.github.collect()
        self.ci_jobs[:] = original
        self.ci_jobs.append(copy.deepcopy(self.ci_jobs[0]))
        with self.assertRaisesRegex(ValueError, "duplicate required job"):
            self.github.collect()

    def test_compose_success_cannot_mask_skipped_required_steps(self):
        self.compose_jobs[0]["steps"][-1]["conclusion"] = "skipped"
        with self.assertRaisesRegex(ValueError, "missing, skipped or failed step"):
            self.github.collect()

    def test_jobs_must_assert_exact_checkout_before_checks(self):
        self.ci_jobs[0]["steps"][0]["name"] = f"Assert checkout {OTHER}"
        with self.assertRaisesRegex(ValueError, "Assert checkout"):
            self.github.collect()
        self.ci_jobs[0]["steps"][0].update(name=f"Assert checkout {SHA}", number=99)
        with self.assertRaisesRegex(ValueError, "before source verification"):
            self.github.collect()

    def test_absent_compose_is_not_non_applicability(self):
        self.compose_runs.clear()
        with self.assertRaisesRegex(ValueError, "compose.yml: no trusted"):
            self.github.collect()


if __name__ == "__main__":
    unittest.main()
