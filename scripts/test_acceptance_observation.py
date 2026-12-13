"""Regression cases for the advisory public replay join."""

import copy
import unittest

from acceptance_observation import INPUTS, RUNS, WORKFLOW, observe
from test_collect_pr_ci_observation import ARGS, BASE, HEAD, RUN, job, setup

MERGE = "c" * 40
BLOB = "d" * 40
OBSERVER = "e" * 40


def replay_fixture():
    run = copy.deepcopy(RUN) | dict(id=31, path=WORKFLOW, status="completed", conclusion="success")
    jobs = [job(11, "register") | dict(run_id=31), job(12, "replay") | dict(run_id=31)]
    jobs[1]["steps"] = [
        dict(name=f"Replay pinned candidate {MERGE} and seeded control", status="completed", conclusion="success")
    ]
    artifacts = [
        dict(
            id=i,
            name=f"{name}-2",
            expired=False,
            digest="sha256:" + "f" * 64,
            workflow_run=dict(id=31, head_sha=HEAD),
        )
        for i, name in enumerate(("registration", "public-replay"), 1)
    ]
    return {
        **{
            f"git/trees/{ref}": dict(truncated=False, tree=[dict(path=k, type=v, sha=BLOB) for k, v in INPUTS.items()])
            for ref in (MERGE, OBSERVER)
        },
        RUNS: dict(total_count=1, workflow_runs=[run]),
        "actions/runs/31/attempts/2/jobs": dict(total_count=2, jobs=jobs),
        "actions/runs/31/artifacts": dict(total_count=2, artifacts=artifacts),
        **{(f"contents/{WORKFLOW}", ref): dict(sha=BLOB) for ref in (BASE, MERGE)},
    }


class PublicReplayTests(unittest.TestCase):
    def setUp(self):
        self.report = dict(repository=ARGS["repo"], pull_request=380, base_sha=BASE, head_sha=HEAD, tested_sha=MERGE)
        self.data = setup() | replay_fixture()
        self.run = self.data[RUNS]["workflow_runs"][0]
        self.jobs = self.data["actions/runs/31/attempts/2/jobs"]["jobs"]
        self.artifacts = self.data["actions/runs/31/artifacts"]["artifacts"]

    def get(self, path, **params):
        return self.data[(path, params["ref"]) if "ref" in params else path]

    def check(self, status, get=None):
        result = observe(get or self.get, self.report, lambda path: BLOB, ARGS["now"], OBSERVER)
        self.assertEqual(result["status"], status)
        self.assertIs(result["independent"], False)
        self.assertEqual("artifacts" in result, status == "replay_observed")
        return result

    def test_exact_join(self):
        result = self.check("replay_observed")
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
        for ref in (BASE, MERGE):
            with self.subTest(ref=ref):
                self.data[(f"contents/{WORKFLOW}", ref)]["sha"] = HEAD
                self.check("workflow_changed")
                self.data[(f"contents/{WORKFLOW}", ref)]["sha"] = BLOB

    def test_changed_tools(self):
        tree = self.data[f"git/trees/{MERGE}"]
        for entry in tree["tree"]:
            with self.subTest(path=entry["path"]):
                entry["sha"] = HEAD
                self.check("tools_changed")
                entry["sha"] = BLOB
        tree["truncated"] = True
        self.assertEqual(self.check("unavailable")["reason"], "binding")

    def test_unexpected_jobs(self):
        page = self.data["actions/runs/31/attempts/2/jobs"]
        for jobs in (self.jobs[:1], self.jobs + [job(13, "other")], [self.jobs[0], self.jobs[1] | dict(name="other")]):
            page.update(total_count=len(jobs), jobs=jobs)
            self.assertEqual(self.check("unavailable")["reason"], "binding")

    def test_duplicate_artifact_name_and_null_digest(self):
        self.artifacts[1]["name"] = "registration-2"
        self.assertEqual(self.check("unavailable")["reason"], "binding")
        self.artifacts[1].update(name="public-replay-2", digest=None)
        self.assertEqual(self.check("unavailable")["reason"], "schema")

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

        result = self.check("unavailable", fail)
        self.assertNotIn("sensitive", str(result))
        self.assertEqual(result["reason"], "api")

    def test_local_workflow_read_failure(self):
        def missing(path):
            raise FileNotFoundError("private")

        result = observe(self.get, self.report, missing, ARGS["now"], OBSERVER)
        self.assertEqual(result["reason"], "local_io")

    def test_failed_and_skipped_jobs(self):
        for conclusion in ("failure", "skipped"):
            self.jobs[0]["conclusion"] = conclusion
            self.check("unsuccessful")
