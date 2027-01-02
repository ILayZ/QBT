"""Signal-path tests with local child processes and mocked database/publication."""

import os
import signal
import sys
import time
import unittest
from tempfile import TemporaryDirectory
from threading import Event, Thread
from unittest.mock import patch

from worker import (
    DRAIN_EXPIRED_EXIT,
    IDLE_STOP_CHECK_SECONDS,
    Drain,
    DrainExpired,
    Poller,
    Settings,
    attempt_alarm,
    execute_cli,
    main,
    process,
    step,
)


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
            self.assertIsNone(main())
        self.assertGreater(renew_call.call_count, 1)
        claim.assert_called_once()
        finish.assert_called_once()
        self.assertEqual(len(finish.call_args.args), 2)  # normal success, not a failure write

    def test_sigterm_during_long_idle_wait_exits_cleanly(self):
        entered_sleep = Event()

        def signal_during_sleep():
            if entered_sleep.wait(2):
                os.kill(os.getpid(), signal.SIGTERM)

        helper = Thread(target=signal_during_sleep)
        helper.start()
        self.addCleanup(helper.join, 3)

        def sleep(seconds):
            self.assertLessEqual(seconds, IDLE_STOP_CHECK_SECONDS)
            entered_sleep.set()
            time.sleep(seconds)

        def poller_with_long_backoff(settings, **kwargs):
            poller = Poller(settings, sleep=sleep, **kwargs)
            poller.idle = settings.idle_max  # Model a worker that has been idle for a long time.
            return poller

        start = time.monotonic()
        with (
            patch("worker.Settings.from_environment", return_value=Settings(idle_max=60)),
            patch("worker.database_pool"),
            patch("worker.initialize_runtime"),
            patch("worker.build_id"),
            patch("worker.Poller", side_effect=poller_with_long_backoff),
            patch("worker.run_once", return_value=False) as iteration,
        ):
            self.assertIsNone(main())
        self.assertTrue(entered_sleep.is_set())
        self.assertLess(time.monotonic() - start, 2)
        iteration.assert_called_once()

    def test_sleep_slices_preserve_idle_database_backoff(self):
        now = 0.0

        def sleep(seconds):
            nonlocal now
            self.assertLessEqual(seconds, IDLE_STOP_CHECK_SECONDS)
            now += seconds

        poller = Poller(Settings(idle_max=3), sleep=sleep, clock=lambda: now, stop_requested=lambda: False)
        poller.wait(False)
        self.assertAlmostEqual(now, 0.5)
        poller.wait(False)
        self.assertAlmostEqual(now, 1.5)
        poller.wait(True)
        self.assertAlmostEqual(now, 1.5)
        self.assertEqual(poller.idle, 0.5)

    def test_attempt_alarm_is_disarmed_before_scratch_cleanup(self):
        for draining in (False, True):
            with self.subTest(draining=draining):
                self._check_scratch_cleanup(draining)

    def _check_scratch_cleanup(self, draining):
        drain = Drain(1)
        scratch = []

        class CheckedDirectory(TemporaryDirectory):
            def __exit__(directory, *args):
                self.assertEqual(signal.getitimer(signal.ITIMER_REAL), (0, 0))
                self.assertIsNone(drain.active_deadline)
                return super().__exit__(*args)

        def simulate(_run, work, _settings, _deadline):
            self.assertGreater(signal.getitimer(signal.ITIMER_REAL)[0], 0)
            self.assertIsNotNone(drain.active_deadline)
            scratch.append(work)
            (work / "partial").write_text("fixture")
            if draining:
                raise DrainExpired
            return True

        with (
            patch("worker.tempfile.TemporaryDirectory", CheckedDirectory),
            patch("worker.simulate", side_effect=simulate),
            patch("worker.finish", return_value=True) as finish,
        ):
            if draining:
                with self.assertRaises(DrainExpired):
                    process(self.run, Settings(), drain)
                finish.assert_not_called()
            else:
                process(self.run, Settings(), drain)
                finish.assert_called_once()
        self.assertEqual(len(scratch), 1)
        self.assertFalse(scratch[0].exists())

    def test_expiry_kills_child_without_failure_publication(self):
        drain = Drain(0.08)
        previous = signal.signal(signal.SIGTERM, drain.stop)
        self.addCleanup(signal.signal, signal.SIGTERM, previous)
        settings = Settings(heartbeat=0.02, timeout=12)

        def simulate(run, work, settings, deadline):
            code = "import time; time.sleep(10)"
            return execute_cli(run, settings, [sys.executable, "-c", code], work / "progress.json",
                               deadline, settings.heartbeat)

        def renew(*_, timeout, **__):
            self.assertLessEqual(timeout, settings.heartbeat)
            signal.raise_signal(signal.SIGTERM)
            # Even a renewal that doesn't promptly honor its timeout cannot
            # keep the child alive until the original attempt deadline.
            time.sleep(2)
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

    def test_stop_during_claim_drains_that_attempt_and_refuses_another(self):
        drain = Drain(1)
        previous = signal.signal(signal.SIGTERM, drain.stop)
        self.addCleanup(signal.signal, signal.SIGTERM, previous)

        def claim_with_stop(*_):
            signal.raise_signal(signal.SIGTERM)
            return self.run

        with (
            patch("worker.claim", side_effect=claim_with_stop) as claim,
            patch("worker.simulate", return_value=True) as simulate,
            patch("worker.finish", return_value=True) as finish,
        ):
            self.assertTrue(step("build", Settings(), False, drain))
            self.assertFalse(step("build", Settings(), False, drain))
        claim.assert_called_once()
        simulate.assert_called_once()
        finish.assert_called_once()
        self.assertEqual(len(finish.call_args.args), 2)

    def test_signal_from_live_helper_during_timer_teardown_only_requests_stop(self):
        drain = Drain(0.10)
        old_alarm = signal.getsignal(signal.SIGALRM)
        old_term = signal.signal(signal.SIGTERM, drain.stop)
        self.addCleanup(signal.signal, signal.SIGTERM, old_term)
        fire = Event()
        sent = Event()
        actual_timer = signal.setitimer

        def notify():
            if fire.wait(2):
                os.kill(os.getpid(), signal.SIGTERM)
                sent.set()

        helper = Thread(target=notify)
        helper.start()
        self.addCleanup(helper.join, 3)

        def teardown_hook(which, delay):
            result = actual_timer(which, delay)
            if delay == 0:
                fire.set()
                self.assertTrue(sent.wait(2))
                # Exercise a late alarm while teardown owns the timer.
                drain.expired()
            return result

        with patch("worker.signal.setitimer", side_effect=teardown_hook):
            with attempt_alarm(time.monotonic() + 5, drain):
                pass
        self.assertIsNotNone(drain.deadline)
        self.assertEqual(signal.getitimer(signal.ITIMER_REAL), (0.0, 0.0))
        self.assertEqual(signal.getsignal(signal.SIGALRM), old_alarm)
        drain.expired()  # A late alarm when nothing is active is harmless.

    def test_active_drain_expiry_returns_distinct_exit_status(self):
        def finish_with_stop(*_, **__):
            signal.raise_signal(signal.SIGTERM)
            time.sleep(2)

        settings = Settings(drain=0.05)
        with (
            patch("worker.Settings.from_environment", return_value=settings),
            patch("worker.database_pool"),
            patch("worker.initialize_runtime"),
            patch("worker.build_id"),
            patch("worker.reconcile"),
            patch("worker.claim", return_value=self.run),
            patch("worker.simulate", return_value=True),
            patch("worker.finish", side_effect=finish_with_stop) as finish,
        ):
            self.assertEqual(main(), DRAIN_EXPIRED_EXIT)
        finish.assert_called_once()

    def test_invalid_budget_is_rejected(self):
        for value in ("0", "nan", "21"):
            with self.subTest(value=value), patch.dict(os.environ, QBT_WORKER_DRAIN_SECONDS=value):
                with self.assertRaises(ValueError):
                    Settings.from_environment()


if __name__ == "__main__":
    unittest.main()
