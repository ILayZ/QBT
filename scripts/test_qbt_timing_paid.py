import base64
import hashlib
import json
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from scripts import qbt_timing_paid as paid

SHA = "a" * 40
NOW = datetime(2026, 12, 16, 16, tzinfo=timezone.utc)
ISSUED = "2026-12-16T16:00:00Z"
EXPIRES = "2026-12-16T17:00:00Z"
KEY_SHA = "1" * 64


class PaidApprovalTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.ctx = {
            "GITHUB_ACTIONS": "true",
            "GITHUB_EVENT_NAME": "workflow_dispatch",
            "GITHUB_REPOSITORY": paid.REPOSITORY,
            "GITHUB_REF": "refs/heads/develop",
            "GITHUB_RUN_NUMBER": "1",
            "GITHUB_RUN_ATTEMPT": "1",
            "GITHUB_WORKFLOW_REF": f"{paid.REPOSITORY}/{paid.WORKFLOW}@refs/heads/develop",
            "GITHUB_WORKFLOW_SHA": SHA,
            "GITHUB_SHA": SHA,
        }

    def new_key(self, name):
        key = self.root / name
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)],
                       capture_output=True, check=True, timeout=5)
        return key

    def sign(self, key, message, *, namespace=paid.NAMESPACE):
        p = self.root / "plan"
        p.write_bytes(message)
        subprocess.run(["ssh-keygen", "-Y", "sign", "-f", str(key), "-n", namespace, str(p)],
                       capture_output=True, check=True, timeout=5)
        return base64.b64encode(p.with_suffix(".sig").read_bytes()).decode()

    def test_exact_plan_signed_by_the_pinned_key(self):
        key = self.new_key("owner")
        pub = key.with_suffix(".pub").read_bytes()
        digest = hashlib.sha256(pub).hexdigest()
        msg = paid.approval_message(SHA, ISSUED, EXPIRES, digest, now=NOW)
        sig = self.sign(key, msg)
        paid.verify_signature(pub, msg, sig)
        plan = json.loads(msg)
        self.assertEqual((plan["max_calls"], plan["run_attempt"], plan["run_number"]), (111, 1, 1))
        self.assertEqual(plan["local_reservation_nano_usd"], 108691200)
        self.assertEqual(plan["approver_key_sha256"], digest)
        for field in plan:
            with self.subTest(field=field):
                changed = paid.replay.canonical({**plan, field: "changed"})
                with self.assertRaisesRegex(paid.GuardError, "does not authorize"):
                    paid.verify_signature(pub, changed, sig)
        other = self.new_key("other")
        with self.assertRaisesRegex(paid.GuardError, "does not authorize"):
            paid.verify_signature(other.with_suffix(".pub").read_bytes(), msg, sig)

    def test_canonical_message_digest(self):
        message = paid.approval_message(SHA, ISSUED, EXPIRES, KEY_SHA, now=NOW)
        self.assertEqual(hashlib.sha256(message).hexdigest(), "afdfff03e3cc0ea73d12f7fa863be5808e9e4b99b4d72a69016aa4fed42fcc2f")

    def test_missing_trust_root_fails_closed(self):
        with self.assertRaisesRegex(paid.GuardError, "disabled"):
            paid.read_public_key(self.root / "missing.pub")

    def test_approval_window(self):
        for now in (NOW, NOW + timedelta(hours=1, seconds=-1)):
            paid.approval_message(SHA, ISSUED, EXPIRES, KEY_SHA, now=now)
        for issued, expires, now in (
            (ISSUED, EXPIRES, NOW + timedelta(hours=1)),
            (ISSUED, EXPIRES, NOW - timedelta(seconds=1)),
            ("2026-12-15T16:59:59Z", EXPIRES, NOW),
            (ISSUED, ISSUED, NOW),
            (ISSUED, "2026-12-16 17:00:00Z", NOW),
            (None, EXPIRES, NOW),
        ):
            with self.subTest(issued=issued, expires=expires, now=now):
                with self.assertRaises(paid.GuardError):
                    paid.approval_message(SHA, issued, expires, KEY_SHA, now=now)
        paid.approval_message(SHA, ISSUED, "2026-12-17T16:00:00Z", KEY_SHA, now=NOW)

    def test_context_disallows_fork_tag_second_run_and_rerun(self):
        self.assertEqual(paid.checked_context(self.ctx), SHA)
        for field, value in {
            "GITHUB_ACTIONS": "false",
            "GITHUB_EVENT_NAME": "pull_request",
            "GITHUB_WORKFLOW_REF": f"{paid.REPOSITORY}/.github/workflows/no-key.yml@refs/heads/develop",
            "GITHUB_REPOSITORY": "someone/QBT",
            "GITHUB_REF": "refs/tags/develop",
            "GITHUB_RUN_NUMBER": "2",
            "GITHUB_RUN_ATTEMPT": "2",
            "GITHUB_WORKFLOW_SHA": "b" * 40,
        }.items():
            with self.subTest(field=field):
                with self.assertRaises(paid.GuardError):
                    paid.checked_context({**self.ctx, field: value})
                with self.assertRaises(paid.GuardError):
                    paid.checked_context({key: val for key, val in self.ctx.items() if key != field})

    def test_preflight_rejects_checkout_mismatch_before_event_read(self):
        with patch.object(paid.subprocess, "check_output", return_value=b"b" * 40):
            with self.assertRaisesRegex(paid.GuardError, "Checked-out revision differs"):
                paid.preflight(self.root / "missing.json", self.root / "candles.csv", self.ctx)

    def test_missing_key_stops_before_reading_candles(self):
        event = self.root / "event.json"
        event.write_text(json.dumps({"inputs": {}}))
        with (
            patch.object(paid.subprocess, "check_output", return_value=SHA.encode()),
            patch.object(paid.collect, "read_event") as read,
        ):
            with self.assertRaisesRegex(paid.GuardError, "disabled"):
                paid.preflight(event, self.root / "candles.csv", self.ctx, public_path=self.root / "missing")
        read.assert_not_called()

    def test_preflight_reports_exact_key_and_rejects_key_file_change(self):
        event = self.root / "event.json"
        key = self.new_key("owner")
        pub = key.with_suffix(".pub")
        digest = hashlib.sha256(pub.read_bytes()).hexdigest()
        message = paid.approval_message(SHA, ISSUED, EXPIRES, digest, now=NOW)
        event.write_text(json.dumps({"inputs": {
            "approval_signature_base64": self.sign(key, message),
            "approval_issued_utc": ISSUED,
            "approval_expires_utc": EXPIRES,
        }}))
        with (
            patch.object(paid, "datetime", wraps=datetime) as clock,
            patch.object(paid.subprocess, "check_output", return_value=SHA.encode()),
            patch.object(paid.collect, "read_event") as read,
            patch.object(paid.collect, "prepare", return_value=(None, None, {})),
        ):
            clock.now.return_value = NOW
            plan = paid.preflight(event, self.root / "candles.csv", self.ctx, public_path=pub)
            self.assertEqual(plan["approver_key_sha256"], digest)
            self.assertEqual(plan["approval_issued_utc"], ISSUED)
            self.assertEqual(plan["approval_sha256"], hashlib.sha256(message).hexdigest())
            read.assert_called_once()
            read.reset_mock()
            pub.write_bytes(pub.read_bytes().strip() + b" another-comment\n")
            with self.assertRaisesRegex(paid.GuardError, "does not authorize"):
                paid.preflight(event, self.root / "candles.csv", self.ctx, public_path=pub)
            read.assert_not_called()

    def test_workflow_does_not_consume_a_secret(self):
        workflow = (Path(__file__).resolve().parents[1] / paid.WORKFLOW).read_text()
        for forbidden in ("secrets.", "environment:", "--execute"):
            self.assertNotIn(forbidden, workflow)


if __name__ == "__main__":
    unittest.main()
