import base64
import json
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from scripts import qbt_timing_paid as paid

SHA = "a" * 40
NOW = datetime(2026, 12, 16, 16, tzinfo=timezone.utc)
EXPIRES = "2026-12-16T17:00:00Z"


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
        msg = paid.approval_message(SHA, EXPIRES, now=NOW)
        key = self.new_key("owner")
        sig = self.sign(key, msg)
        paid.verify_signature(key.with_suffix(".pub"), msg, sig)
        plan = json.loads(msg)
        self.assertEqual((plan["max_calls"], plan["run_attempt"], plan["run_number"]), (111, 1, 1))
        self.assertEqual(plan["local_reservation_nano_usd"], 108691200)
        for field in ("commit", "requests_sha256", "freeze_sha256", "max_calls", "expires_utc"):
            with self.subTest(field=field):
                changed = paid.replay.canonical({**plan, field: "changed"})
                with self.assertRaisesRegex(paid.GuardError, "does not authorize"):
                    paid.verify_signature(key.with_suffix(".pub"), changed, sig)
        other = self.new_key("other")
        with self.assertRaisesRegex(paid.GuardError, "does not authorize"):
            paid.verify_signature(other.with_suffix(".pub"), msg, sig)

    def test_missing_trust_root_fails_closed(self):
        with self.assertRaisesRegex(paid.GuardError, "disabled"):
            paid.verify_signature(self.root / "missing.pub", b"", None)

    def test_expired_or_long_approvals_fail(self):
        for now in (NOW + timedelta(hours=2), NOW - timedelta(days=1)):
            with self.assertRaisesRegex(paid.GuardError, "expired or valid for more"):
                paid.approval_message(SHA, EXPIRES, now=now)
        with self.assertRaises(paid.GuardError):
            paid.approval_message(SHA, "2026-12-16 17:00:00Z", now=NOW)

    def test_context_disallows_fork_tag_second_run_and_rerun(self):
        self.assertEqual(paid.checked_context(self.ctx), SHA)
        for field, value in {
            "GITHUB_EVENT_NAME": "pull_request",
            "GITHUB_REPOSITORY": "someone/QBT",
            "GITHUB_REF": "refs/tags/develop",
            "GITHUB_RUN_NUMBER": "2",
            "GITHUB_RUN_ATTEMPT": "2",
            "GITHUB_WORKFLOW_SHA": "b" * 40,
        }.items():
            with self.subTest(field=field):
                with self.assertRaises(paid.GuardError):
                    paid.checked_context({**self.ctx, field: value})

    def test_invalid_signature_stops_before_reading_candles(self):
        event = self.root / "event.json"
        event.write_text(json.dumps({"inputs": {"approval_expires_utc": EXPIRES}}))
        with (
            patch.object(paid.subprocess, "check_output", return_value=SHA.encode()),
            patch.object(paid, "approval_message", return_value=b"planned"),
            patch.object(paid.collect, "read_event") as read,
        ):
            with self.assertRaisesRegex(paid.GuardError, "disabled"):
                paid.preflight(event, self.root / "candles.csv", self.ctx, public_path=self.root / "missing")
        read.assert_not_called()

    def test_accepts_only_small_nonresetting_inference_key(self):
        ok = {"limit": Decimal("0.20"), "limit_remaining": Decimal("0.19"), "limit_reset": None,
              "is_management_key": False, "is_provisioning_key": False}
        paid.check_key("test-only", fetch=lambda _: ok)
        for changes in ({"limit": 1}, {"limit": None}, {"limit_reset": "daily"},
                        {"limit_remaining": Decimal("0.01")}, {"is_management_key": True},
                        {"is_provisioning_key": True}, {"limit_remaining": Decimal("NaN")}):
            with self.subTest(changes=changes):
                with self.assertRaisesRegex(paid.GuardError, "non-resetting cap"):
                    paid.check_key("test-only", fetch=lambda _, changes=changes: {**ok, **changes})
        with self.assertRaisesRegex(paid.GuardError, "missing or malformed"):
            paid.check_key("bad\n", fetch=lambda _: self.fail("malformed key reached metadata API"))


if __name__ == "__main__":
    unittest.main()
