import copy
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

import check_pr_evidence as evidence

NOW = datetime(2026, 12, 12, tzinfo=timezone.utc)
ARGS = dict(repo="ILayZ/QBT", pr=382, base="a" * 40, head="b" * 40, tested="c" * 40, now=NOW)


def fixture(paths=None):
    rows = []
    for index, (_, workflow, name) in enumerate(
        (evidence.PYTHON, evidence.BUILD, evidence.SUPPLY, evidence.E2E), 1
    ):
        rows.append(dict(id=index, workflow=workflow, name=name, app="github-actions", tested_sha="c" * 40,
                         conclusion="success", completed_at="2026-12-11T23:50:00Z",
                         artifact_id=None, artifact_sha256=None))
    return dict(schema=evidence.SNAPSHOT, repository="ILayZ/QBT", pull_request=382, base_sha="a" * 40,
                head_sha="b" * 40, tested_sha="c" * 40, collected_at="2026-12-11T23:55:00Z",
                changed_paths=["apps/agents/runtime.sql"] if paths is None else paths, checks=rows)


class EvidenceTest(unittest.TestCase):
    def test_checked_in_example_rebuilds_byte_for_byte(self):
        root = Path(__file__).resolve().parents[1] / "docs/examples/pr-evidence"
        snapshot = evidence.strict_load(root / "trusted-snapshot.synthetic.json")
        saved = (root / "verification-evidence.synthetic.json").read_text()
        self.assertEqual(evidence.canonical(evidence.build(snapshot, **ARGS)), saved)

    def test_policy_and_deterministic_counts(self):
        for path, tier, count in (("apps/agents/runtime.sql", "high", 4), ("crates/a/src/lib.rs", "high", 4),
                                  ("apps/web/app.js", "high", 4), ("scripts/example.py", "standard", 3),
                                  ("docs/example.md", "docs", 0)):
            with self.subTest(path=path):
                snapshot = fixture([path])
                first = evidence.build(snapshot, **ARGS)
                snapshot["checks"].reverse()
                self.assertEqual(first, evidence.build(snapshot, **ARGS))
                self.assertEqual(first["risk"], tier)
                self.assertEqual(first["summary"]["verified"], count)
                self.assertEqual(first["summary"]["not_applicable"], int(tier == "docs"))

    def test_negative_check_conclusions_staleness_and_missing(self):
        for outcome, status in (("failure", "failed"), ("cancelled", "failed"), ("skipped", "skipped"),
                                ("neutral", "failed"), ("stale", "failed"), ("stale-time", "stale"),
                                ("absent", "missing")):
            with self.subTest(outcome=outcome):
                snapshot = fixture()
                if outcome == "absent":
                    snapshot["checks"].pop()
                elif outcome == "stale-time":
                    snapshot["checks"][-1]["completed_at"] = "2026-12-10T23:50:00Z"
                else:
                    snapshot["checks"][-1]["conclusion"] = outcome
                summary = evidence.build(snapshot, **ARGS)["summary"]
                self.assertEqual(summary[status], 1)
                self.assertEqual(summary["verified"], 3)

    def test_runtime_and_deployment_paths_require_e2e(self):
        for path in ("apps/platform/test_browser.py", "apps/web/app.js", "apps/mcp/server.py",
                     "sdk/python/qbt/client.py", "apps/cli/src/main.rs", "compose.shared.yaml",
                     "ops/docker-compose.yml", "ops/Dockerfile", "ops/worker.Dockerfile",
                     "ops/Dockerfile.worker", "platform/migrations/next.py"):
            with self.subTest(path=path):
                snapshot = fixture([path])
                snapshot["checks"].pop()
                manifest = evidence.build(snapshot, **ARGS)
                self.assertEqual(manifest["risk"], "high")
                self.assertEqual(manifest["requirements"][-1]["id"], "e2e")
                self.assertEqual(manifest["summary"]["missing"], 1)

    def test_evidence_controls_remain_high_without_any_runtime_changes(self):
        for path in ("scripts/check_pr_evidence.py", "scripts/collect_pr_ci_observation.py",
                     "scripts/hosted_pr_evidence.py", "scripts/pr_evidence_gate.py",
                     "docs/examples/pr-evidence/verification-evidence.schema.json"):
            with self.subTest(path=path):
                snapshot = fixture([path])
                snapshot["checks"].pop()
                manifest = evidence.build(snapshot, **ARGS)
                self.assertEqual(manifest["risk"], "high")
                self.assertEqual(manifest["requirements"][-1]["id"], "e2e")
                self.assertEqual(manifest["summary"]["missing"], 1)

    def test_pending_requires_null_completion_and_is_not_missing(self):
        snapshot = fixture()
        row = snapshot["checks"][-1]
        row.update(conclusion=None, completed_at=None)
        result = evidence.build(snapshot, **ARGS)
        self.assertEqual(result["summary"]["pending"], 1)
        self.assertEqual(result["summary"]["missing"], 0)
        row["completed_at"] = snapshot["collected_at"]
        with self.assertRaisesRegex(ValueError, "pending check"):
            evidence.build(snapshot, **ARGS)
        row.update(conclusion="success", completed_at=None)
        with self.assertRaises(ValueError):
            evidence.build(snapshot, **ARGS)

    def test_artifact_fields_must_be_present_or_null_together(self):
        for artifact, digest in ((1, None), (None, "d" * 64)):
            with self.subTest(artifact=artifact):
                snapshot = fixture()
                snapshot["checks"][-1].update(artifact_id=artifact, artifact_sha256=digest)
                with self.assertRaisesRegex(ValueError, "artifact"):
                    evidence.build(snapshot, **ARGS)
        snapshot = fixture()
        snapshot["checks"][-1].update(artifact_id=1, artifact_sha256="d" * 64)
        self.assertEqual(evidence.build(snapshot, **ARGS)["summary"]["verified"], 4)

    def test_same_name_in_another_workflow_cannot_satisfy_requirement(self):
        snapshot = fixture()
        snapshot["checks"][-1]["workflow"] = ".github/workflows/other.yml"
        self.assertEqual(evidence.build(snapshot, **ARGS)["summary"]["missing"], 1)

    def test_untrusted_or_malformed_metadata(self):
        values = (
            ("snapshot", "repository", "other/QBT"), ("snapshot", "pull_request", True),
            ("snapshot", "base_sha", "f" * 40), ("snapshot", "head_sha", "f" * 40),
            ("snapshot", "tested_sha", "f" * 40), ("snapshot", "collected_at", "2026-12-10T23:55:00Z"),
            ("snapshot", "collected_at", "2026-12-12T00:00:01Z"), ("snapshot", "changed_paths", []),
            ("snapshot", "changed_paths", ["docs/../apps/agents/x.md"]),
            ("check", "app", "fake"), ("check", "tested_sha", "b" * 40), ("check", "id", True),
            ("check", "id", 1), ("check", "artifact_id", 9),
            ("check", "completed_at", "2026-12-11T23:59:00Z"),
        )
        for scope, key, value in values:
            with self.subTest(scope=scope, key=key, value=value):
                snapshot = fixture()
                target = snapshot if scope == "snapshot" else snapshot["checks"][-1]
                target[key] = value
                with self.assertRaises(ValueError):
                    evidence.build(snapshot, **ARGS)
        snapshot = fixture()
        snapshot["checks"].append({**snapshot["checks"][-1], "id": 5})
        with self.assertRaises(ValueError):
            evidence.build(snapshot, **ARGS)

    def test_duplicate_keys_and_invalid_json(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "evidence.json"
            for value in (b'{"risk":"docs","risk":"high"}', b'{"value":NaN}', b'\xff', b'x' * (2**21 + 1)):
                with self.subTest(length=len(value)):
                    path.write_bytes(value)
                    with self.assertRaises(ValueError):
                        evidence.strict_load(path)

    def test_cli_exit_codes_and_forged_manifest(self):
        def utc_now():
            return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            trusted, manifest = root / "trusted.json", root / "manifest.json"
            base = [sys.executable, evidence.__file__, "--trusted-snapshot", str(trusted), "--repo", ARGS["repo"],
                    "--pr", str(ARGS["pr"]), "--base", ARGS["base"], "--head", ARGS["head"],
                    "--tested", ARGS["tested"]]
            snapshot = fixture()
            snapshot["collected_at"] = utc_now()
            for row in snapshot["checks"]:
                row["completed_at"] = snapshot["collected_at"]
            trusted.write_text(evidence.canonical(snapshot))
            good = subprocess.run(base, capture_output=True, text=True, check=True)
            manifest.write_text(good.stdout)
            self.assertEqual(subprocess.run([*base, "--verify", str(manifest)], capture_output=True).returncode, 0)
            incomplete = copy.deepcopy(snapshot)
            incomplete["checks"].pop()
            trusted.write_text(evidence.canonical(incomplete))
            self.assertEqual(subprocess.run(base, capture_output=True).returncode, 1)
            forged = subprocess.run([*base, "--verify", str(manifest)], capture_output=True, text=True)
            self.assertEqual(forged.returncode, 2)
            self.assertIn("manifest differs", forged.stderr)
            snapshot["checks"][-1].update(conclusion=None, completed_at=None)
            trusted.write_text(evidence.canonical(snapshot))
            pending = subprocess.run(base, capture_output=True, text=True)
            self.assertEqual(pending.returncode, 1)
            self.assertIn('"pending": 1', pending.stdout)


if __name__ == "__main__":
    unittest.main()
