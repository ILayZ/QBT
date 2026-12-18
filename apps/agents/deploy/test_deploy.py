"""Standard-library tests for the staging heartbeat and simulated venue."""

import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from decimal import Decimal
from io import StringIO
from pathlib import Path
from threading import Event
from unittest.mock import patch

from apps.agents.deploy import poll_fixture, supervisor
from apps.agents.deploy.fake_venue import FakeVenue
from apps.agents.deploy.supervisor import LEASE_TTL, beat, healthy
from apps.agents.venue_contract import OrderIntent, VenueRejected, VenueUnavailable


class StagingTest(unittest.TestCase):
    def test_persisted_fill_after_lost_reply_is_found_not_resubmitted(self):
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp) / "venue.sqlite"
            order = OrderIntent("stable", "TEST", "buy", Decimal("1"), Decimal("10"))
            original = FakeVenue(file, lose_reply=True)
            with self.assertRaises(VenueUnavailable):
                original.submit(order)
            restart = FakeVenue(file)
            found = restart.lookup("stable", "TEST")
            self.assertEqual(found.status, "filled")
            self.assertEqual(found.filled_quantity, Decimal("1"))
            self.assertEqual(restart.counters(), (1, 1))
            self.assertIsNone(restart.lookup("unknown", "TEST"))
            with self.assertRaises(VenueRejected):
                restart.lookup("stable", "INVALID")
            with self.assertRaises(VenueRejected):
                restart.submit(order)
            self.assertEqual(restart.counters(), (1, 2))

    def test_health_is_fail_closed_for_stale_missing_or_corrupt_heartbeat(self):
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / "heartbeat.json"
            self.assertFalse(healthy(marker, now=1000))
            with patch("time.time", return_value=1000):
                beat(marker, paused=True)
            self.assertTrue(json.loads(marker.read_text())["paused"])
            self.assertTrue(healthy(marker, now=1001))
            self.assertFalse(healthy(marker, now=999))
            self.assertFalse(healthy(marker, now=1000 + LEASE_TTL))
            marker.write_text("{bad protocol")
            self.assertFalse(healthy(marker, now=1001))

    def test_supervised_health_reports_model_stop_without_marking_live_worker_dead(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            marker = directory / "poll-heartbeat.json"
            with patch("time.time", return_value=1000):
                poll_fixture.update_heartbeat(marker, {
                    "event": "tick_result",
                    "reason": "provider_failure",
                    "model_health_available": True,
                    "model_stop_reason": "budget_exhausted",
                    "model_sample_epoch": 999.0,
                    "untrusted": "provider credential fixture",
                })
                with (
                    patch.object(poll_fixture, "state_dir", return_value=directory),
                    patch("sys.argv", ["poll_fixture", "health"]),
                    redirect_stdout(StringIO()) as output,
                    self.assertRaises(SystemExit) as result,
                ):
                    poll_fixture.main()
            self.assertEqual(result.exception.code, 0)
            self.assertEqual(json.loads(output.getvalue()), {
                "heartbeat_fresh": True, "runtime_healthy": True,
                "model_health_available": True, "model_stop_reason": "budget_exhausted",
            })
            self.assertNotIn("provider credential fixture", marker.read_text())
            stale_sample = supervisor.health_report(marker, 999 + LEASE_TTL)
            self.assertTrue(stale_sample["heartbeat_fresh"])
            self.assertFalse(stale_sample["model_health_available"])
            self.assertIsNone(stale_sample["model_stop_reason"])

    def test_blocked_or_failed_model_telemetry_never_waits_in_heartbeat_path(self):
        entered, release, entered_again, release_again = Event(), Event(), Event(), Event()
        observations = []

        def read():
            observations.append(1)
            if len(observations) == 1:
                entered.set()
                if not release.wait(5):
                    raise AssertionError("tick waited for blocked telemetry")
                raise RuntimeError("private diagnostic detail")
            entered_again.set()
            release_again.wait(5)
            return "overage"

        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(StringIO()) as output:
            marker = Path(tmp) / "poll-heartbeat.json"
            sampler = poll_fixture.ModelHealthSampler(read)
            try:
                line = json.dumps({"event": "tick_result", "reason": "policy_hold"})
                poll_fixture.publish_tick(marker, line, sampler)
                self.assertTrue(entered.wait(2))
                for _ in range(3):
                    poll_fixture.publish_tick(marker, line, sampler)
                    self.assertTrue(supervisor.healthy(marker))
                    report = supervisor.health_report(marker)
                    self.assertFalse(report["model_health_available"])
                    self.assertIsNone(report["model_stop_reason"])
                self.assertEqual(len(output.getvalue().splitlines()), 4)
                self.assertEqual(observations, [1])
                release.set()
                self.assertTrue(entered_again.wait(2))
                # The unexpected first failure did not make stale health
                # available or terminate the sampler.
                self.assertEqual(sampler.report(), {})
                self.assertNotIn("private diagnostic detail", marker.read_text())
                self.assertEqual(observations, [1, 1])
            finally:
                sampler.close()
                release.set()
                release_again.set()
            marker.unlink()
            sampler._worker.join(2)
            self.assertFalse(sampler._worker.is_alive())
            self.assertEqual(sampler.report(), {})
            self.assertFalse(marker.exists())

    def test_synthetic_drill_diagnostics_preserve_assertion_without_exposing_other_errors(self):
        for error, expected in (
            (
                supervisor.DrillFailure("dispatch marker was not durable"),
                "drill failed: dispatch marker was not durable",
            ),
            (RuntimeError("postgresql://secret"), "RuntimeError"),
        ):
            with (
                self.subTest(error=type(error).__name__),
                patch("sys.argv", ["supervisor", "drill"]),
                patch.object(supervisor, "runtime_dsn", return_value="not-used"),
                patch.object(supervisor, "drill", side_effect=error),
                redirect_stderr(StringIO()) as stderr,
            ):
                self.assertEqual(supervisor.main(), 1)
                self.assertEqual(stderr.getvalue(), f"agents staging: {expected}\n")
