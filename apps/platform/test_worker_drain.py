"""Signal-path tests with local child processes and mocked database/publication."""

import os
import signal
import sys
import time
import unittest
from unittest.mock import patch

from worker import Drain, DrainExpired, Settings, execute_cli, main, step


@unittest.skipUnless(hasattr(signal, "setitimer"), "POSIX interval timer required")
class WorkerDrainTest(unittest.TestCase):
    def setUp(self):
        self.run = {"id": "run", "project_id": "project"}

    def test_active_cli_keeps_renewing_and_worker_does_not_claim_again(self):
        settings = Settings(heartbeat=0.02, timeout=4, drain=2)

        def simulate(run, work, settings, deadline):
            return execute_cli(run, settings, [sys.executable, "-c", "import time; time.sleep(.20)"],
                               work / "progress.json", deadline, settings.heartbeat)

        def renew(*_, **__):
            if renew_call.call_count == 1:
                signal.raise_signal(signal.SIGTERM)
            return True

        with patch("worker.Settings.from_environment", return_value=settings), patch("worker.database_pool"), \
                patch("worker.initialize_runtime"), patch("worker.build_id"), patch("worker.reconcile"), \
                patch("worker.claim", return_value=self.run) as claim, patch("worker.simulate", side_effect=simulate), \
                patch("worker.renew", side_effect=renew) as renew_call, \
                patch("worker.finish", return_value=True) as finish:
            main()
        self.assertGreater(renew_call.call_count, 1)
        claim.assert_called_once()
        finish.assert_called_once()
        self.assertEqual(len(finish.call_args.args), 2)  # normal success, not a failure write

    def test_expiry_kills_child_without_failure_publication(self):
        drain = Drain(0.08)
        previous = signal.signal(signal.SIGTERM, drain.stop)
        self.addCleanup(signal.signal, signal.SIGTERM, previous)
        settings = Settings(heartbeat=0.02, timeout=12)

        def simulate(run, work, settings, deadline):
            code = "import time; time.sleep(10)"
            return execute_cli(run, settings, [sys.executable, "-c", code], work / "progress.json",
                               deadline, settings.heartbeat)

        def renew(*_, **__):
            signal.raise_signal(signal.SIGTERM)
            return True

        start = time.monotonic()
        with patch("worker.claim", return_value=self.run), patch("worker.simulate", side_effect=simulate), \
                patch("worker.renew", side_effect=renew), patch("worker.finish") as finish, \
                self.assertLogs("qbt.worker", level="WARNING") as logs, self.assertRaises(DrainExpired):
            step("build", settings, False, drain)
        self.assertLess(time.monotonic() - start, 2)
        finish.assert_not_called()
        self.assertEqual(logs.records[0].getMessage(), "drain_deadline_lease_left_to_expire")

    def test_publication_deadline_does_not_attempt_a_second_write(self):
        drain = Drain(0.05)
        previous = signal.signal(signal.SIGTERM, drain.stop)
        self.addCleanup(signal.signal, signal.SIGTERM, previous)

        def blocked_publication(*_, **__):
            signal.raise_signal(signal.SIGTERM)
            time.sleep(2)

        with patch("worker.claim", return_value=self.run), patch("worker.simulate", return_value=True), \
                patch("worker.finish", side_effect=blocked_publication) as finish, self.assertRaises(DrainExpired):
            step("build", Settings(), False, drain)
        finish.assert_called_once()

    def test_inflight_reconcile_cannot_start_a_claim_after_stop(self):
        drain = Drain(1)
        with patch("worker.reconcile", side_effect=lambda *_: setattr(drain, "deadline", time.monotonic())), \
                patch("worker.claim") as claim:
            self.assertFalse(step("build", Settings(), True, drain))
        claim.assert_not_called()

    def test_invalid_budget_is_rejected(self):
        for value in ("0", "nan", "21"):
            with self.subTest(value=value), patch.dict(os.environ, QBT_WORKER_DRAIN_SECONDS=value):
                with self.assertRaises(ValueError):
                    Settings.from_environment()


if __name__ == "__main__":
    unittest.main()
