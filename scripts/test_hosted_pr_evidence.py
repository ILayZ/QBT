"""Exercise the hosted adapter with synthetic GitHub control-plane responses."""
import copy
import json
import os
import tempfile
import unittest
from http.client import IncompleteRead
from pathlib import Path
from unittest.mock import patch

from check_pr_evidence import build
from hosted_pr_evidence import TEST_STEPS, WORKFLOW, collect_hosted, main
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
    for ref in (BASE, MERGE):
        data[(f"contents/{WORKFLOW}", ref)] = {"sha": WORKFLOW_BLOB}
    data["pulls/380/reviews"] = [
        {"id": 123, "state": "APPROVED", "commit_id": HEAD, "submitted_at": "2026-12-11T23:59:00Z",
         "user": {"id": 1, "login": "reviewer"}},
    ]
    return data, {"action": "completed", "repository": REPO, "workflow_run": copy.deepcopy(run)}


def hosted(data, event, get=None):
    if get is None:
        def get(key, **params):
            return data[(key, params["ref"])] if "ref" in params else data[key]
    return collect_hosted(get, event=event, repo=ARGS["repo"],
                          expected_ci_blob_sha=WORKFLOW_BLOB, observer_sha=OBSERVER, now=ARGS["now"])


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
        for ref in (BASE, MERGE, None):
            with self.subTest(ref=ref):
                data, event = make_fixture()
                if ref is None:
                    data["pulls/380/files"][0]["filename"] = WORKFLOW
                else:
                    data[(f"contents/{WORKFLOW}", ref)]["sha"] = HEAD
                with self.assertRaisesRegex(ValueError, "CI definition|trusted observer revision"):
                    hosted(data, event)

    def test_mixed_checkout_shas_and_step_before_assertion_rejected(self):
        for disagree in (False, True):
            with self.subTest(disagree=disagree):
                data, event = make_fixture()
                steps = data["actions/runs/30/attempts/2/jobs"]["jobs"][0]["steps"]
                if disagree:
                    steps[0]["name"] = f"Assert checkout {HEAD}"
                else:
                    steps[1]["number"] = 1
                with self.assertRaisesRegex(ValueError, "single verified merge checkout|before checkout verification"):
                    hosted(data, event)

    def test_workflow_run_superseded_during_review_lookup(self):
        for new_run_id in (False, True):
            with self.subTest(new_run_id=new_run_id):
                data, event = make_fixture()

                def get(key, *, data=data, new_run_id=new_run_id, **params):
                    if key == "pulls/380/reviews":
                        runs = data["actions/workflows/ci.yml/runs"]["workflow_runs"]
                        if new_run_id:
                            runs.append({**runs[0], "id": 31, "created_at": "2026-12-11T23:11:00Z"})
                            data["actions/workflows/ci.yml/runs"]["total_count"] += 1
                        else:
                            runs[0]["run_attempt"] += 1
                    return data[(key, params["ref"])] if "ref" in params else data[key]

                with self.assertRaisesRegex(ValueError, "run or attempt changed"):
                    hosted(data, event, get)

    def test_docs_only_never_claims_verified_checkout(self):
        data, event = make_fixture()
        data["pulls/380/files"][0]["filename"] = "docs/usage.md"
        snapshot, report, observation, provenance = hosted(data, event)
        self.assertIsNone(snapshot)
        self.assertIsNone(report)
        self.assertIsNone(provenance)
        self.assertEqual(observation["risk"], "docs")

    def test_skipped_and_pending_are_unmeasured_and_do_not_earn_credit(self):
        data, event = make_fixture()
        rows = data["actions/runs/30/attempts/2/jobs"]["jobs"]
        rows[0].update(conclusion="skipped", steps=[])
        rows[1].update(status="queued", conclusion=None, completed_at=None, steps=[])
        snapshot, report, observation, _ = hosted(data, event)
        self.assertEqual(report, build(snapshot, **ARGS, tested=MERGE))
        for status in ("skipped", "pending"):
            self.assertEqual(report["summary"][status], 1)
            self.assertEqual(observation["summary"][status], 1)
            result = next(r for r in report["requirements"] if r["status"] == status)
            self.assertIsNone(result["check"]["tested_sha"])
        self.assertEqual(report["summary"]["missing"], 0)
        self.assertEqual(report["summary"]["verified"], 2)

    def test_incomplete_response_creates_bound_unavailable_receipt_without_secrets(self):
        _, event = make_fixture()
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root) / "evidence"
            directory.mkdir()
            payload = Path(root) / "event.json"
            payload.write_text(json.dumps(event))
            summary = Path(root) / "summary"
            argv = ["hosted_pr_evidence.py", str(directory)]
            env = {"GITHUB_REPOSITORY": ARGS["repo"], "GITHUB_EVENT_PATH": str(payload),
                   "QBT_OBSERVER_SHA": OBSERVER, "GITHUB_STEP_SUMMARY": str(summary),
                   "GH_TOKEN": "unused-secret"}
            with patch.dict(os.environ, env, clear=True), patch("sys.argv", argv), patch(
                "hosted_pr_evidence.github_getter"
            ) as getter:
                getter.return_value.side_effect = IncompleteRead(b"private-data")
                self.assertEqual(main(), 0)
                getter.assert_called_once_with(ARGS["repo"])
            receipt = (directory / "unavailable.json").read_text()
            self.assertNotIn("private-data", receipt)
            self.assertNotIn("unused-secret", receipt)
            self.assertEqual(json.loads(receipt)["source_run"], 30)
            self.assertEqual(json.loads(receipt)["phase"], "actions_metadata")
            self.assertIn("PR #380", summary.read_text())
            self.assertIn("30/2", summary.read_text())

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
