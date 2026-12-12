"""Exercise the hosted adapter with synthetic GitHub control-plane responses."""
import copy
import unittest

from check_pr_evidence import build
from hosted_pr_evidence import TEST_STEPS, WORKFLOW, collect_hosted
from test_collect_pr_ci_observation import ARGS, BASE, HEAD, REPO, setup

MERGE = "c" * 40
WORKFLOW_BLOB = "d" * 40
OBSERVER = "e" * 40


def make_fixture():
    data = setup()
    pr = data["pulls/380"]
    pr["state"] = "open"
    run = data["actions/runs/30"]
    run.update(workflow_id=40, status="completed", conclusion="success")
    distinct = data["actions/workflows/ci.yml/runs"]["workflow_runs"][0]
    distinct.update(workflow_id=40, status="completed", conclusion="success")
    data["actions/workflows/40"] = {"path": WORKFLOW, "id": 40}
    rows = data["actions/runs/30/attempts/2/jobs"]["jobs"]
    for row in rows:
        names = [f"Assert checkout {MERGE}", *TEST_STEPS[row["name"]]]
        row["steps"] = [
            {"name": name, "number": n, "status": "completed", "conclusion": "success"}
            for n, name in enumerate(names, 2)
        ]
    data[f"git/commits/{MERGE}"] = {"sha": MERGE, "parents": [{"sha": BASE}, {"sha": HEAD}]}
    data[f"contents/{WORKFLOW}"] = {"sha": WORKFLOW_BLOB}
    data["pulls/380/reviews"] = [
        {"id": 123, "state": "APPROVED", "commit_id": HEAD, "submitted_at": "2026-12-11T23:59:00Z",
         "user": {"id": 1, "login": "reviewer"}},
    ]
    return data, {"action": "completed", "repository": REPO, "workflow_run": copy.deepcopy(run)}


def hosted(data, event):
    return collect_hosted(lambda key, **_: data[key], event=event, repo=ARGS["repo"],
                          trusted_blob=WORKFLOW_BLOB, observer_sha=OBSERVER, now=ARGS["now"])


class HostedEvidenceTest(unittest.TestCase):
    def test_exact_merge_produces_independently_rebuildable_manifest(self):
        data, event = make_fixture()
        snapshot, report, observation, provenance = hosted(data, event)
        self.assertEqual(report["tested_sha"], MERGE)
        self.assertIsNone(observation["tested_sha"])
        self.assertEqual(report["summary"]["verified"], 4)
        self.assertEqual(report, build(snapshot, **ARGS, tested=MERGE))
        self.assertEqual(provenance["source_attempt"], 2)
        self.assertEqual(provenance["reviews"][0]["reviewer"], "reviewer")
        self.assertEqual(provenance["baseline_regression"]["status"], "not_run")
        self.assertEqual(provenance["exceptions_applied"], [])

    def test_wrong_workflow_bytes_or_modified_workflow_are_not_evidence(self):
        for changed in (False, True):
            with self.subTest(changed=changed):
                data, event = make_fixture()
                if changed:
                    data["pulls/380/files"][0]["filename"] = WORKFLOW
                else:
                    data[f"contents/{WORKFLOW}"]["sha"] = HEAD
                with self.assertRaisesRegex(ValueError, "CI definition|trusted observer revision"):
                    hosted(data, event)

    def test_wrong_merge_parents_rejected_even_with_successful_jobs(self):
        data, event = make_fixture()
        data[f"git/commits/{MERGE}"]["parents"].reverse()
        with self.assertRaisesRegex(ValueError, "exact base/head merge"):
            hosted(data, event)

    def test_successful_job_without_successful_required_step_is_rejected(self):
        data, event = make_fixture()
        data["actions/runs/30/attempts/2/jobs"]["jobs"][0]["steps"][-1]["conclusion"] = "skipped"
        with self.assertRaisesRegex(ValueError, "did not run every required step"):
            hosted(data, event)

    def test_successful_job_without_successful_checkout_is_rejected(self):
        data, event = make_fixture()
        data["actions/runs/30/attempts/2/jobs"]["jobs"][0]["steps"][0]["conclusion"] = "skipped"
        with self.assertRaisesRegex(ValueError, "did not verify checkout"):
            hosted(data, event)

    def test_new_attempt_rejects_old_event(self):
        data, event = make_fixture()
        data["actions/runs/30"]["run_attempt"] = 3
        with self.assertRaisesRegex(ValueError, "changed after the webhook"):
            hosted(data, event)

    def test_missing_and_failed_job_do_not_pass_even_with_approval(self):
        data, event = make_fixture()
        rows = data["actions/runs/30/attempts/2/jobs"]
        rows["jobs"][0]["conclusion"] = "failure"
        rows["jobs"].pop()
        rows["total_count"] -= 1
        _, report, _, _ = hosted(data, event)
        self.assertEqual(report["summary"]["failed"], 1)
        self.assertEqual(report["summary"]["missing"], 1)


if __name__ == "__main__":
    unittest.main()
