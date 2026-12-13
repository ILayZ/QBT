"""Regression cases for the advisory public replay join."""

import copy
import unittest

from acceptance_observation import RUNS, WORKFLOW, observe
from test_collect_pr_ci_observation import ARGS, BASE, HEAD, RUN, job, setup

MERGE = "c" * 40
BLOB = "d" * 40


class PublicReplayTests(unittest.TestCase):
    def setUp(self):
        self.report = dict(repository=ARGS["repo"], pull_request=380, base_sha=BASE, head_sha=HEAD, tested_sha=MERGE)
        self.run = copy.deepcopy(RUN) | dict(path=WORKFLOW, status="completed", conclusion="success")
        self.jobs = [job(1, "register"), job(2, "replay")]
        self.jobs[1]["steps"] = [
            dict(name=f"Replay pinned candidate {MERGE} and seeded control", status="completed", conclusion="success")
        ]
        self.artifacts = [
            dict(
                id=i,
                name=f"{name}-2",
                expired=False,
                digest="sha256:" + "f" * 64,
                workflow_run=dict(id=30, head_sha=HEAD),
            )
            for i, name in enumerate(("registration", "public-replay"), 1)
        ]
        self.data = setup() | {
            RUNS: dict(total_count=1, workflow_runs=[self.run]),
            "actions/runs/30/attempts/2/jobs": dict(total_count=2, jobs=self.jobs),
            "actions/runs/30/artifacts": dict(total_count=2, artifacts=self.artifacts),
            **{(f"contents/{WORKFLOW}", ref): dict(sha=BLOB) for ref in (BASE, MERGE)},
        }

    def get(self, path, **params):
        return self.data[(path, params["ref"]) if "ref" in params else path]

    def check(self, status, get=None):
        result = observe(get or self.get, self.report, lambda path: BLOB, ARGS["now"])
        self.assertEqual(result["status"], status)
        self.assertIs(result["independent"], False)
        self.assertEqual("artifacts" in result, status == "observed_success")
        return result

    def test_exact_join(self):
        result = self.check("observed_success")
        self.assertEqual(result["artifacts"]["public-replay"]["id"], 2)
        self.assertEqual(result["tested_sha"], MERGE)

    def test_wrong_origin(self):
        for change in (dict(path="CI"), dict(event="workflow_dispatch"), dict(head_sha=BASE)):
            with self.subTest(change=change):
                self.data[RUNS]["workflow_runs"] = [self.run | change]
                self.check("not_observed")

    def test_incomplete_or_failed_run(self):
        self.run.update(status="in_progress", conclusion=None)
        self.check("pending")
        self.run.update(status="completed", conclusion="failure")
        self.check("unsuccessful")

    def test_wrong_workflow(self):
        self.data[(f"contents/{WORKFLOW}", MERGE)]["sha"] = HEAD
        self.check("workflow_changed")

    def test_bad_artifact(self):
        original = self.artifacts[0]
        for change in (
            dict(expired=True),
            dict(id=2),
            dict(name="registration-1"),
            dict(digest="sha256:abc"),
            dict(workflow_run=dict(id=30, head_sha=BASE)),
        ):
            with self.subTest(change=change):
                self.artifacts[0] = original | change
                self.check("unavailable")

    def test_stale_or_mismatched_job(self):
        original = self.jobs[1]
        for change in (
            dict(steps=[]),
            dict(run_attempt=1),
            dict(head_sha=BASE),
            dict(steps=[original["steps"][0] | dict(name=f"Replay pinned candidate {HEAD} and seeded control")]),
        ):
            with self.subTest(change=change):
                self.jobs[1] = original | change
                self.check("unavailable")
        self.jobs[1] = original | dict(completed_at="2026-12-10T23:59:00Z")
        self.check("stale")

    def test_superseded_during_collection(self):
        def get(path, **params):
            if path.endswith("/artifacts"):
                self.data[RUNS]["workflow_runs"] = [self.run | dict(run_attempt=3)]
            return self.get(path, **params)

        self.check("unavailable", get)

    def test_api_error_redacted(self):
        def fail(*args, **kwargs):
            raise OSError("sensitive")

        self.assertNotIn("sensitive", str(self.check("unavailable", fail)))
