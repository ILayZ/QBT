"""Offline-only verification of the scheduled feed-to-collector boundary."""

import copy
import io
import json
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
import zipfile
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from apps.agents import lab_collector as collector
from apps.agents import lab_feed as feed
from apps.agents import lab_forward as forward
from apps.agents.model_gateway import HttpResponse
from apps.agents.paper import InvalidInput, hash_bytes, json_bytes
from apps.agents.tests.test_lab_collector import CONFIG, PROMPT, response
from apps.agents.tests.test_lab_forward import START, plan, stamp

N = 168
STEP = timedelta(hours=1)


class FeedRunnerTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / "capture.sqlite3"
        self.now = START - STEP
        self.model_calls = []

    def initialize(self, *, fixture=True, **updates):
        raw = plan()
        raw.update(feed_id=feed.FIXTURE_FEED if fixture else feed.KRAKEN_FEED, model_id=CONFIG.model,
                   prompt_sha256=hash_bytes(PROMPT), end=stamp(START + STEP * N), bar_seconds=3600)
        raw["gate"].update(train=[0, 40], holdouts=[[40, 104], [104, 168]])
        raw["gate"]["thresholds"]["min_bars"] = 40
        raw["gate"]["lab_spec"].update(symbol=feed.SYMBOL, every_bars=24, max_deferral_bars=2)
        config = replace(CONFIG, model=CONFIG.model if fixture else "example-2030-01-01",
                         max_calls=N, max_reserved_nano_usd=N * CONFIG.reservation)
        raw["model_id"] = config.model
        raw.update(updates)
        forward.register(self.path, raw, clock=lambda: self.now)
        collector.configure(self.path, config, PROMPT, clock=lambda: self.now)

    def fake_model(self, *args):
        self.model_calls.append(args)
        return response(action="buy")

    def tick(self, **kw):
        return feed.tick(self.path, PROMPT, fixture=kw.pop("fixture", True), clock=lambda: self.now,
                         sleep=kw.pop("sleep", lambda secs: None), **kw)

    def at_close(self, slot):
        self.now = START + STEP * (slot + 1)

    def test_complete_rehearsal_and_byte_identical_v3_replay(self):
        self.initialize()
        with patch.object(feed, "_get", side_effect=AssertionError("network not allowed")), \
                patch.object(feed.gateway, "_https_post", side_effect=AssertionError("model not allowed")):
            for slot in range(N):
                self.at_close(slot)
                tick = self.tick(model_transport=self.fake_model)
                self.assertEqual((tick["outcome"], tick["slot"], tick["feed_attempts"]), ("captured", slot, 1))
                self.assertEqual(self.tick()["outcome"], "complete" if slot == N - 1 else "waiting_for_close")
            self.assertEqual(len(self.model_calls), N)
        self.assertEqual({r["state"] for r in collector.audit(self.path)["attempts"]}, {"captured"})
        for slot, model_call in enumerate(self.model_calls):
            packet = json.loads(json.loads(model_call[3])["messages"][1]["content"])
            self.assertEqual(set(packet), collector.FIELDS)
            self.assertEqual(packet["bar_open"], stamp(START + STEP * slot))
            self.assertEqual(packet["bar_close"], stamp(START + STEP * (slot + 1)))
            self.assertNotEqual(packet["open"], "999")
        archive = forward.export(self.path)
        self.assertEqual(archive, forward.export(self.path))
        with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
            for name in ("bars.csv", "shadow-spec.json", "comparison-spec.json"):
                (self.root / name).write_bytes(bundle.read(name))
            evidence = json.loads(bundle.read("evidence.json"))
        self.assertEqual(len(evidence["rows"]), N)
        for name, spec in (("lab", "comparison-spec.json"), ("lab_gate", "shadow-spec.json")):
            args = [sys.executable, "-m", "apps.agents." + name, "run", "--bars", str(self.root / "bars.csv"),
                    "--spec", str(self.root / spec)]
            if name == "lab_gate":
                args.extend(["--bootstrap-seed", "17"])
            first = subprocess.check_output(args, timeout=30)
            self.assertEqual(first, subprocess.check_output(args, timeout=30))
            if name == "lab_gate":
                result = json.loads(first)
                self.assertEqual(result["schema_version"], 3)
                for row in result["holdouts"]:
                    self.assertEqual(row["bootstrap"]["status"], "available")

    def test_live_and_fixture_feed_revisions_cannot_be_interchanged(self):
        self.initialize()
        self.at_close(0)
        with self.assertRaisesRegex(InvalidInput, "pinned"):
            self.tick(fixture=False)
        self.assertEqual(collector.audit(self.path)["attempts"], [])

    def test_restart_retries_only_feed_until_capture_then_next_slot(self):
        self.initialize()
        self.at_close(0)
        calls = []

        def unavailable(epoch, timeout):
            calls.append((epoch, timeout))
            return HttpResponse(503, b"secret upstream error")

        bad = self.tick(feed_transport=unavailable, model_transport=self.fake_model)
        self.assertEqual((bad["outcome"], bad["feed_attempts"], bad["feed_reason"]),
                         ("feed_unavailable", 3, "upstream_unavailable"))
        self.assertEqual({x[0] for x in calls}, {int(START.timestamp())})
        self.assertEqual(collector.audit(self.path)["attempts"], [])
        self.assertEqual(self.tick(model_transport=self.fake_model)["outcome"], "captured")
        self.assertEqual(self.tick(model_transport=self.fake_model)["outcome"], "waiting_for_close")
        self.at_close(1)
        self.assertEqual(self.tick(model_transport=self.fake_model)["slot"], 1)
        self.assertEqual(len(self.model_calls), 2)

    def test_http_200_kraken_errors_retry_only_when_all_are_recognized_transient(self):
        self.initialize()
        self.at_close(0)
        calls = []

        def mixed_errors(epoch, timeout):
            calls.append(epoch)
            return HttpResponse(200, json_bytes({"error": ["EService:Unavailable", "EGeneral:Secret"]}))

        result = self.tick(feed_transport=mixed_errors, model_transport=self.fake_model)
        self.assertEqual((result["outcome"], result["feed_reason"], len(calls)),
                         ("feed_unavailable", "upstream_error", 1))
        self.assertNotIn("Secret", str(result))
        self.assertEqual(collector.audit(self.path)["attempts"], [])
        transient = iter(["EAPI:Rate limit exceeded", "EService:Unavailable"])

        def recovering(epoch, timeout):
            error = next(transient, None)
            if error is not None:
                return HttpResponse(200, json_bytes({"error": [error]}))
            return feed._fixture_get(epoch, timeout)

        sleeps = []
        result = self.tick(feed_transport=recovering, model_transport=self.fake_model, sleep=sleeps.append)
        self.assertEqual((result["outcome"], result["feed_attempts"]), ("captured", 3))
        self.assertEqual(sleeps, [feed.RETRY_DELAY] * 2)
        self.assertEqual(len(self.model_calls), 1)

    def test_transport_deadline_stops_tick_without_restarting_read(self):
        self.initialize()
        self.at_close(0)
        calls = []

        def deadline(*args):
            calls.append(args)
            raise feed.FeedError("transport_deadline")

        result = self.tick(feed_transport=deadline, model_transport=self.fake_model)
        self.assertEqual((result["outcome"], result["feed_reason"], len(calls)),
                         ("feed_unavailable", "transport_deadline", 1))
        self.assertEqual(collector.audit(self.path)["attempts"], [])
        self.assertEqual(self.tick(model_transport=self.fake_model)["outcome"], "captured")

    def test_deadline_after_reservation_is_expiry_and_is_not_retried(self):
        self.initialize()
        self.at_close(0)
        opened = self.now
        expired = START + STEP * 2
        times = iter([opened] * 4 + [expired] * 2)
        result = feed.tick(self.path, PROMPT, fixture=True, clock=lambda: next(times),
                           model_transport=self.fake_model)
        self.assertEqual((result["outcome"], result["model_reason"]), ("slot_expired", "expired"))
        self.assertEqual(self.model_calls, [])
        self.assertEqual(collector.audit(self.path)["attempts"][0]["failure"], "expired")
        self.at_close(1)
        self.assertEqual(self.tick(model_transport=self.fake_model)["outcome"], "slot_expired")
        self.assertEqual(self.model_calls, [])

    def test_model_failure_remains_terminal_after_restarts(self):
        self.initialize()
        self.at_close(0)
        failed = self.tick(model_transport=lambda *_: HttpResponse(503, b"upstream"))
        self.assertEqual(failed["outcome"], "model_failed")
        self.at_close(1)
        def never(*_):
            self.fail("attempted slot must not touch the feed or model")

        self.assertEqual(self.tick(feed_transport=never, model_transport=never)["outcome"], "model_failed")
        self.assertEqual(len(collector.audit(self.path)["attempts"]), 1)

    def test_reserved_is_not_replayed_even_after_deadline(self):
        self.initialize()
        self.at_close(0)
        # Simulate the durable reservation left before a process died after dispatch.
        with sqlite3.connect(self.path) as conn:
            conn.execute("INSERT INTO collector_attempt VALUES(?, ?)", (0, json_bytes({"state": "reserved"})))
        self.at_close(1)
        def never(*_):
            self.fail("reserved slot must not touch the feed or model")

        self.assertEqual(self.tick(feed_transport=never, model_transport=never)["outcome"], "model_reserved")

    def test_concurrent_tick_never_resends_and_can_resume(self):
        self.initialize()
        self.at_close(0)
        entered, release = threading.Event(), threading.Event()

        def inflight(*args):
            entered.set()
            if not release.wait(5):
                raise AssertionError("test failed to release collector")
            return self.fake_model(*args)

        out = []
        worker = threading.Thread(target=lambda: out.append(self.tick(model_transport=inflight)))
        worker.start()
        try:
            self.assertTrue(entered.wait(2))
            self.assertEqual(self.tick(model_transport=self.fake_model)["outcome"], "model_reserved")
        finally:
            release.set()
            worker.join(5)
        self.assertEqual(out[0]["outcome"], "captured")
        self.assertEqual(len(self.model_calls), 1)
        self.at_close(1)
        self.assertEqual(self.tick(model_transport=self.fake_model)["slot"], 1)

    def test_late_feed_read_does_not_report_expiry_for_concurrently_captured_slot(self):
        self.initialize()
        self.at_close(0)

        def slow_read(epoch, timeout):
            first = self.tick(model_transport=self.fake_model)
            self.assertEqual(first["outcome"], "captured")
            self.at_close(1)
            return feed._fixture_get(epoch, timeout)

        result = self.tick(feed_transport=slow_read, model_transport=self.fake_model)
        self.assertEqual((result["slot"], result["outcome"]), (0, "already_captured"))
        self.assertEqual(len(self.model_calls), 1)
        self.assertFalse(forward.status(self.path, clock=lambda: self.now)["expired"])

    def test_feed_crossing_deadline_cannot_reserve(self):
        self.initialize()
        self.at_close(0)

        def late(epoch, timeout):
            self.at_close(1)
            return feed._fixture_get(epoch, timeout)

        self.assertEqual(self.tick(feed_transport=late)["outcome"], "slot_expired")
        self.assertEqual(self.tick()["outcome"], "slot_expired")
        self.assertEqual(collector.audit(self.path)["attempts"], [])

    def test_recorded_kraken_ohlc_uses_closed_bar_only(self):
        raw = (Path(__file__).parent / "fixtures" / "kraken_btcusd_ohlc_20261208.json").read_bytes()
        reply = HttpResponse(200, raw)
        opening = datetime(2026, 12, 8, 18, tzinfo=timezone.utc)
        closing = opening + STEP
        self.assertEqual(feed._observation(reply, opening, closing, feed.KRAKEN_FEED), {
            "feed_id": feed.KRAKEN_FEED, "symbol": "BTC/USD", "bar_open": "2026-12-08T18:00:00Z",
            "bar_close": "2026-12-08T19:00:00Z", "open": "46878.9", "close": "47590.3",
        })
        with self.assertRaisesRegex(feed.FeedError, "awaiting_exact_finalized_bar"):
            feed._observation(reply, closing, closing + STEP, feed.KRAKEN_FEED)

    def test_outage_evidence_is_visible_and_incomplete_replay_is_refused(self):
        self.initialize()
        self.at_close(1)  # No scheduler tick for slot zero before its deadline.
        status = forward.status(self.path, clock=lambda: self.now)
        self.assertEqual((status["expired"], status["expired_slot"], status["captured"]), (True, 0, 0))
        self.assertEqual(self.tick()["outcome"], "slot_expired")
        self.assertEqual(collector.audit(self.path)["attempts"], [])
        with self.assertRaisesRegex(InvalidInput, "capture is incomplete"):
            forward.export(self.path)

    def test_exact_slot_validated_and_unfinished_row_rejected(self):
        self.initialize()
        self.at_close(0)
        opening = START
        closing = START + STEP
        epoch = int(opening.timestamp())
        payload = json.loads(feed._fixture_get(epoch, 1).body)
        cases = []
        for reason in ("awaiting_exact_finalized_bar", "future_snapshot", "invalid_bar_sequence",
                       "wrong_pair", "invalid_payload"):
            raw = copy.deepcopy(payload)
            rows = raw["result"]["XXBTZUSD"]
            if reason == "awaiting_exact_finalized_bar":
                rows.pop()
            elif reason == "future_snapshot":
                rows[-1][0] += 3600
            elif reason == "invalid_bar_sequence":
                rows[-1][0] = rows[0][0]
            elif reason == "wrong_pair":
                raw["result"]["ETHUSD"] = raw["result"].pop("XXBTZUSD")
            else:
                rows[0][1] = "NaN"
            cases.append((reason, HttpResponse(200, json_bytes(raw))))
        for reason, reply in cases:
            with self.subTest(reason=reason):
                with self.assertRaisesRegex(feed.FeedError, reason):
                    feed._observation(reply, opening, closing, feed.FIXTURE_FEED)
                result = self.tick(feed_transport=lambda *_, response=reply: response)
                self.assertEqual((result["outcome"], result["feed_reason"]), ("feed_unavailable", reason))
        self.assertEqual(collector.audit(self.path)["attempts"], [])

    def test_https_transport_uses_fixed_public_endpoint_and_never_redirects(self):
        epoch = int(START.timestamp())
        with patch.object(feed.http.client, "HTTPSConnection") as https:
            conn = https.return_value
            conn.getresponse.return_value.status = 302
            result = feed._get(epoch, 1)
        self.assertEqual(result.status, 302)
        https.assert_called_once_with("api.kraken.com", timeout=1)
        conn.request.assert_called_once_with(
            "GET", f"/0/public/OHLC?pair=XBTUSD&interval=60&since={epoch - 3600}",
            headers={"Accept": "application/json", "Accept-Encoding": "identity"},
        )
        conn.getresponse.return_value.read.assert_not_called()
        conn.close.assert_called_once()

    def test_default_fixture_path_captures_without_live_transports(self):
        self.initialize()
        self.at_close(0)
        with patch.object(feed.http.client, "HTTPSConnection", side_effect=AssertionError("network not allowed")):
            result = self.tick()
        self.assertEqual(result["outcome"], "captured")
        self.assertEqual(collector.audit(self.path)["attempts"][0]["proposal"], "buy")

    def test_cli_fixture_always_uses_local_mode(self):
        start = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0) + STEP
        self.now = start - STEP
        self.initialize(start=stamp(start), end=stamp(start + N * STEP))
        prompt = self.root / "prompt"
        prompt.write_bytes(PROMPT)
        result = subprocess.check_output([sys.executable, "-m", "apps.agents.lab_feed", "--mode", "fixture",
                                          "--journal", str(self.path), "--prompt", str(prompt)], timeout=5)
        self.assertEqual(json.loads(result)["outcome"], "waiting_for_close")


if __name__ == "__main__":
    unittest.main()
