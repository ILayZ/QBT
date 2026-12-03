"""Idle backoff and reconcile throttling for the worker poll loop; needs no database."""

import os
import unittest
from unittest.mock import patch

from worker import IDLE_SECONDS, Poller, Settings


class PollerTest(unittest.TestCase):
    def test_idle_sleep_doubles_up_to_the_maximum_and_resets_after_a_claim(self):
        sleeps = []
        poller = Poller(Settings(), sleep=sleeps.append)
        for _ in range(4):
            poller.wait(False)
        self.assertEqual(sleeps, [0.5, 1, 2, 2])

        poller.wait(True)
        self.assertEqual(sleeps, [0.5, 1, 2, 2])

        poller.wait(False)
        self.assertEqual(sleeps[-1], IDLE_SECONDS)

    def test_idle_sleep_stays_at_the_base_when_maximum_is_base(self):
        sleeps = []
        poller = Poller(Settings(idle_max=0.5), sleep=sleeps.append)
        for _ in range(3):
            poller.wait(False)
        self.assertEqual(sleeps, [0.5, 0.5, 0.5])

    def test_reconcile_runs_first_then_once_per_lease(self):
        now = [100.0]
        poller = Poller(Settings(lease=10), clock=lambda: now[0])
        self.assertTrue(poller.should_reconcile())
        now[0] = 109.9
        self.assertFalse(poller.should_reconcile())
        now[0] = 110.0
        self.assertTrue(poller.should_reconcile())

    def test_idle_max_is_read_from_environment(self):
        for value in ("0.4", "inf", "abc"):
            with self.subTest(value=value), patch.dict(os.environ, {"QBT_WORKER_IDLE_MAX_SECONDS": value}):
                with self.assertRaises(ValueError):
                    Settings.from_environment()
        with patch.dict(os.environ, {"QBT_WORKER_IDLE_MAX_SECONDS": "3"}):
            self.assertEqual(Settings.from_environment().idle_max, 3)


if __name__ == "__main__":
    unittest.main()
