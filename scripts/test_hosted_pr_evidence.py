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
from pr_evidence_gate import EXCEPTION, MARKER, reviewer_ids
from test_acceptance_observation import replay_fixture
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


def hosted(data, event, get=None, *, allowed_reviewers=frozenset()):
    if get is None:
        def get(key, **params):
            return data[(key, params["ref"])] if "ref" in params else data[key]
    return collect_hosted(get, event=event, repo=ARGS["repo"],
                          expected_ci_blob_sha=WORKFLOW_BLOB, observer_sha=OBSERVER, now=ARGS["now"],
                          allowed_reviewers=allowed_reviewers)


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
        self.assertEqual(provenance["gate"]["blockers"], ["baseline-regression", "independent-review"])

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
            ) as getter, patch("hosted_pr_evidence.workflow_blob", return_value=WORKFLOW_BLOB):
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


class GateTest(unittest.TestCase):
    def setUp(self):
        self.data, self.event = make_fixture()
        self.data["pulls/380"].update(user={"id": 2}, commits=1)
        self.data["pulls/380/commits"] = [{"sha": HEAD, "author": {"id": 2}, "committer": {"id": 3}}]
        self.review = self.data["pulls/380/reviews"][0]
        self.review["user"]["type"] = "User"
        self.review["author_association"] = "MEMBER"
        self.exception = {
            "schema": EXCEPTION, "repository": ARGS["repo"], "pull_request": 380,
            "base_sha": BASE, "head_sha": HEAD, "tested_sha": MERGE,
            "requirement": "baseline-regression", "reason_code": "not_a_bug_fix",
            "rationale": "Adds optional report output without correcting a runtime defect.",
            "expires_at": "2026-12-12T12:00:00Z",
        }
        self.set_approval()

    def set_approval(self):
        self.review["body"] = "Approved after reading the patch." + MARKER + json.dumps(self.exception) + "\n```"

    def gate(self, allowed=frozenset({1})):
        _, _, _, provenance = hosted(self.data, self.event, allowed_reviewers=allowed)
        return provenance["gate"]

    def test_exact_scoped_exception_receipt(self):
        gate = self.gate()
        self.assertEqual(gate["verdict"], "eligible")
        self.assertEqual(gate["blockers"], [])
        self.assertEqual(gate["exceptions_applied"][0]["review_id"], 123)
        self.assertEqual(gate["exceptions_applied"][0]["reviewer_id"], 1)
        self.assertEqual(gate["exceptions_applied"][0]["rationale"], self.exception["rationale"])
        self.assertNotIn("Approved after reading", json.dumps(gate))

    def test_configured_individual_associations(self):
        for association in ("OWNER", "MEMBER", "COLLABORATOR"):
            with self.subTest(association=association):
                self.review["author_association"] = association
                self.assertEqual(self.gate()["verdict"], "eligible")

    def test_disposition_edit_or_dismissal_during_collection_is_unavailable(self):
        for replacement in ({"state": "DISMISSED"}, {"body": "Exception withdrawn."}):
            with self.subTest(replacement=replacement):
                review_reads = 0

                def get(key, *, replacement=replacement, **params):
                    nonlocal review_reads
                    if key == "pulls/380/reviews":
                        review_reads += 1
                        if review_reads == 2:
                            return [self.review | replacement]
                    return self.data[(key, params["ref"])] if "ref" in params else self.data[key]

                with self.assertRaisesRegex(ValueError, "review or exception changed"):
                    hosted(self.data, self.event, get, allowed_reviewers=frozenset({1}))

    def test_self_approval_by_pr_author_or_attributed_contributor_is_ignored(self):
        for who in (2, 3):
            with self.subTest(who=who):
                self.review["user"]["id"] = who
                gate = self.gate(frozenset({who}))
                self.assertEqual(gate["blockers"], ["baseline-regression", "independent-review"])
                self.assertEqual(gate["exceptions_applied"], [])

    def test_bot_and_unconfigured_identity_cannot_approve(self):
        self.assertEqual(self.gate(frozenset())["verdict"], "blocked")
        self.review["user"]["type"] = "Bot"
        self.assertEqual(self.gate()["verdict"], "blocked")
        self.review["user"]["type"] = "User"
        self.review["author_association"] = "NONE"
        self.assertEqual(self.gate()["verdict"], "blocked")

    def test_changes_requested_and_dismissal_supersede_approval(self):
        for state in ("CHANGES_REQUESTED", "DISMISSED"):
            with self.subTest(state=state):
                latest = self.review | {"id": 124, "state": state, "submitted_at": "2026-12-12T00:00:00Z"}
                self.data["pulls/380/reviews"] = [latest, self.review]
                gate = self.gate()
                self.assertEqual(gate["verdict"], "blocked")
                self.assertEqual(gate["exceptions_applied"], [])
                self.assertIn("independent-review", gate["blockers"])
                self.assertEqual("changes-requested" in gate["blockers"], state == "CHANGES_REQUESTED")

    def test_plain_review_is_not_regression_evidence(self):
        self.review["body"] = "LGTM"
        self.assertEqual(self.gate()["blockers"], ["baseline-regression"])

    def test_wrong_binding_including_expired_exception_cannot_pass(self):
        for key, value in {
            "repository": "other/repo", "pull_request": 381, "base_sha": HEAD, "head_sha": BASE,
            "tested_sha": HEAD, "requirement": "e2e", "reason_code": "other",
            "expires_at": "2026-12-12T00:00:00Z", "rationale": " ",
        }.items():
            with self.subTest(key=key):
                original = self.exception[key]
                self.exception[key] = value
                self.set_approval()
                self.assertEqual(self.gate()["blockers"], ["baseline-regression"])
                self.exception[key] = original

    def test_old_approval_is_rejected(self):
        self.review["commit_id"] = BASE
        self.assertEqual(self.gate()["blockers"], ["baseline-regression", "independent-review"])

    def test_skipped_or_failed_check_cannot_be_waived(self):
        job = self.data["actions/runs/30/attempts/2/jobs"]["jobs"][0]
        for state in ("skipped", "failure"):
            with self.subTest(state=state):
                job["conclusion"] = state
                gate = self.gate()
                self.assertEqual(gate["verdict"], "blocked")
                self.assertTrue(gate["blockers"])
                self.assertEqual(gate["exceptions_applied"], [])

    def test_incomplete_or_unattributed_commit_metadata_blocks_while_retaining_ci_bundle(self):
        self.data["pulls/380"]["commits"] = 2
        snapshot, report, _, provenance = hosted(self.data, self.event, allowed_reviewers=frozenset({1}))
        self.assertIsNotNone(snapshot)
        self.assertEqual(report["summary"]["verified"], 4)
        self.assertEqual(provenance["gate"]["verdict"], "blocked")
        self.assertEqual(provenance["gate"]["blockers"], ["contributor-attribution"])
        self.data["pulls/380"]["commits"] = 1
        self.data["pulls/380/commits"][0]["author"] = None
        snapshot, report, _, provenance = hosted(self.data, self.event, allowed_reviewers=frozenset({1}))
        self.assertIsNotNone(snapshot)
        self.assertEqual(report["summary"]["verified"], 4)
        self.assertEqual(provenance["gate"]["verdict"], "blocked")
        self.assertEqual(provenance["gate"]["blockers"], ["contributor-attribution"])

    def test_crlf_multiline_long_prose_and_trailing_whitespace_exception(self):
        prose = ("Line one of review.\r\n" + "Detailed verification note. " * 25 + "\r\nLine three.")
        self.assertGreater(len(prose), 512)
        body = (prose + "\r\n\r\n```qbt-evidence-exception\r\n"
                + json.dumps(self.exception, indent=2).replace("\n", "\r\n")
                + "\r\n```\r\n  \r\n")
        self.review["body"] = body
        gate = self.gate()
        self.assertEqual(gate["verdict"], "eligible")
        self.assertEqual(gate["rejected_exceptions"], [])
        self.assertEqual(len(gate["exceptions_applied"]), 1)

    def test_rejected_exception_records_fixed_code_without_body_text(self):
        self.review["body"] = "Secret prose marker." + MARKER + "{not-json\n```"
        gate = self.gate()
        self.assertEqual(gate["verdict"], "blocked")
        self.assertEqual(gate["blockers"], ["baseline-regression"])
        self.assertEqual(gate["rejected_exceptions"], [
            {"review_id": 123, "reviewer_id": 1, "reason": "invalid_exception_json"},
        ])
        self.assertNotIn("Secret prose marker", json.dumps(gate))

    def test_edited_review_provenance_rejects_other_or_unattributed_editor(self):
        self.review["last_edited_at"] = "2026-12-11T23:59:30Z"
        self.review["editor_id"] = 2
        gate = self.gate()
        self.assertEqual(gate["verdict"], "blocked")
        self.assertEqual(gate["rejected_exceptions"], [
            {"review_id": 123, "reviewer_id": 1, "reason": "review_edited_by_other"},
        ])
        self.review["editor_id"] = None
        gate = self.gate()
        self.assertEqual(gate["verdict"], "blocked")
        self.assertEqual(gate["rejected_exceptions"], [
            {"review_id": 123, "reviewer_id": 1, "reason": "review_edit_unattributed"},
        ])
        self.review["editor_id"] = 1
        gate = self.gate()
        self.assertEqual(gate["verdict"], "eligible")
        self.assertEqual(gate["rejected_exceptions"], [])

    def test_clock_skew_gate_error_retains_ci_bundle(self):
        self.review["submitted_at"] = "2026-12-12T00:00:05Z"
        snapshot, report, _, provenance = hosted(self.data, self.event, allowed_reviewers=frozenset({1}))
        self.assertIsNotNone(snapshot)
        self.assertEqual(report["summary"]["verified"], 4)
        self.assertEqual(provenance["gate"]["verdict"], "blocked")
        self.assertEqual(provenance["gate"]["blockers"], ["gate-evaluation-error"])

    def test_main_records_replay_without_changing_gate(self):
        self.data.update(replay_fixture())
        self.check_main_replay("replay_observed")

    def test_malformed_reviewer_ids_in_main_retains_ci_bundle(self):
        self.check_main_replay("unavailable")

    def check_main_replay(self, status):
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root) / "evidence"
            directory.mkdir()
            payload = Path(root) / "event.json"
            payload.write_text(json.dumps(self.event))
            summary = Path(root) / "summary"
            argv = ["hosted_pr_evidence.py", str(directory)]
            env = {"GITHUB_REPOSITORY": ARGS["repo"], "GITHUB_EVENT_PATH": str(payload),
                   "QBT_OBSERVER_SHA": OBSERVER, "GITHUB_STEP_SUMMARY": str(summary),
                   "QBT_EVIDENCE_REVIEWER_IDS": "not-json"}

            def get(key, **params):
                return self.data[(key, params["ref"])] if "ref" in params else self.data[key]

            with patch.dict(os.environ, env, clear=True), patch("sys.argv", argv), patch(
                "hosted_pr_evidence.github_getter", return_value=get
            ), patch("hosted_pr_evidence.workflow_blob", return_value=WORKFLOW_BLOB), patch(
                "hosted_pr_evidence.datetime"
            ) as mock_dt:
                mock_dt.now.return_value = ARGS["now"]
                self.assertEqual(main(), 0)
                core = {path: path.read_bytes() for path in directory.iterdir()}
                self.assertEqual(len(core), 4)
                argv.append("--replay-only")
                interrupted = patch("hosted_pr_evidence.observe_replay", side_effect=KeyboardInterrupt)
                with interrupted, self.assertRaises(KeyboardInterrupt):
                    main()
                self.assertEqual(core, {path: path.read_bytes() for path in directory.iterdir()})
                self.assertEqual(main(), 0)
            self.assertFalse((directory / "unavailable.json").exists())
            self.assertTrue((directory / "trusted-snapshot.json").exists())
            replay = json.loads((directory / "public-replay-observation.json").read_text())
            self.assertEqual(replay["status"], status)
            self.assertIn(f"public replay {status}", summary.read_text())
            if status == "replay_observed":
                self.assertEqual(replay["artifacts"]["public-replay"]["id"], 2)
                self.assertEqual(replay["tested_sha"], MERGE)
            else:
                self.assertEqual(replay["reason"], "schema")
                self.assertIn("[schema]", summary.read_text())
            self.assertIs(replay["independent"], False)
            provenance = json.loads((directory / "provenance.json").read_text())
            self.assertEqual(provenance["gate"]["verdict"], "blocked")
            self.assertEqual(provenance["gate"]["blockers"], ["reviewer-config"])

    def test_standard_risk_is_eligible_when_ci_verified(self):
        self.data["pulls/380/files"][0]["filename"] = "scripts/example.py"
        gate = self.gate(frozenset())
        self.assertEqual(gate["risk"], "standard")
        self.assertEqual(gate["verdict"], "eligible")
        self.assertEqual(gate["blockers"], [])

    def test_reviewer_configuration_is_bounded_and_typed(self):
        self.assertEqual(reviewer_ids(""), frozenset())
        self.assertEqual(reviewer_ids("[1, 2]"), frozenset({1, 2}))
        for invalid in ("[0]", "[true]", "[1, 1]", '{"id":1}', "abc", "[" + ",".join(["1"] * 33) + "]"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                reviewer_ids(invalid)


if __name__ == "__main__":
    unittest.main()
