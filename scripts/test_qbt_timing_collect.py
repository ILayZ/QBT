import base64
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from apps.agents.model_gateway import HttpResponse
from scripts import qbt_timing_collect as m


class CollectorTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.csv = self.root / "candles.csv"
        self.csv.write_bytes(b"fixture")
        self.signal = "2026-01-01T00:00:00Z"
        self.frozen = {"freeze_sha256": m.FREEZE, "observations": [
            {"id": self.signal, "closed_bars": []},
            {"id": "2026-01-01T01:00:00Z", "closed_bars": []},
            {"id": "2026-01-01T02:00:00Z", "closed_bars": []},
        ]}
        p = patch.multiple(
            m, CALLS=3, BUDGET=3 * 979_200,
            CANDLES=hashlib.sha256(self.csv.read_bytes()).hexdigest(),
        )
        p.start()
        self.addCleanup(p.stop)
        p = patch.object(m, "REQUESTS_SHA256", "bb69967eb13a3af37955047fec2b33d1b32a020714e5659e57dc499b1a836f89")
        p.start()
        self.addCleanup(p.stop)
        p = patch.multiple(m.replay, packet=lambda *_: self.frozen, load_bars=lambda *_: [])
        p.start()
        self.addCleanup(p.stop)
        self.cfg, self.jobs, self.plan = m.prepare(self.csv)
        self.output = self.root / "journal.jsonl"
        self.calls = 0

    def fake(self, host, path, headers, body, timeout, limit):
        self.calls += 1
        self.assertEqual(headers["Authorization"], "Bearer fixture-key")
        return HttpResponse(200, json.dumps({
            "provider": "OpenAI",
            "model": self.cfg.model,
            "usage": {"prompt_tokens": 250, "completion_tokens": 12, "cost": 0.000065},
            "choices": [{"finish_reason": "stop", "message": {"content": '{"action":"defer"}'}}],
        }).encode())

    def collect(self, transport=None, key="fixture-key"):
        return m.collect(self.cfg, self.jobs, self.plan, self.output, self.csv, key,
                         transport=transport or self.fake)

    def test_paid_request_bytes_are_pinned(self):
        with patch.object(m.lab, "_request_body", return_value=b'{"reasoning":"high"}'):
            with self.assertRaisesRegex(ValueError, "unexpected request bodies"):
                m.prepare(self.csv)
        self.assertEqual(self.plan["requests_sha256"], m.REQUESTS_SHA256)

    def test_collect_records_deferral_as_wait(self):
        with patch.object(m.replay, "replay", return_value={"events": 3}) as score:
            self.collect()
        self.assertEqual(self.calls, 3)
        score.assert_called_once_with(self.csv, {
            "freeze_sha256": m.FREEZE,
            "decisions": {signal: "wait" for signal, _ in self.jobs},
        })
        lines = list(map(json.loads, self.output.read_text().splitlines()))
        self.assertEqual([x["event"] for x in lines], ["plan"] + ["reserved", "response"] * 3 + ["summary"])
        self.assertEqual(lines[-1]["holdout_provenance"], m.PROVENANCE)
        self.assertNotIn("fixture-key", self.output.read_text())

    def test_stop_after_error(self):
        def fail_second(*args):
            if self.calls == 1:
                self.calls += 1
                return HttpResponse(429, b"not logged")
            return self.fake(*args)

        with self.assertRaisesRegex(ValueError, "stopped without retry"):
            self.collect(fail_second)
        self.assertEqual(self.calls, 2)
        last = json.loads(self.output.read_text().splitlines()[-1])
        self.assertEqual((last["event"], last["slot"], last["error"]), ("response", 1, "rate_limited"))
        self.assertNotIn("not logged", self.output.read_text())

    def test_existing_journal_refused(self):
        self.output.write_text("untouched")
        with self.assertRaises(FileExistsError):
            self.collect()
        self.assertEqual((self.calls, self.output.read_text()), (0, "untouched"))

    def test_bad_key_is_refused_before_journal(self):
        for key in ("", "bad\n", "bad space", "é", "a" * 2049, None):
            with self.subTest(key_present=bool(key)):
                with self.assertRaisesRegex(ValueError, "invalid experiment environment key"):
                    self.collect(key=key)
        self.assertFalse(self.output.exists())
        self.assertEqual(self.calls, 0)

    def test_event_rejects_bad_holdout(self):
        event = self.root / "event.json"
        event.write_text(json.dumps({"inputs": {"holdout_base64": base64.b64encode(b"tampered").decode()}}))
        with self.assertRaisesRegex(ValueError, "CSV does not match"):
            m.read_event(event, self.output)
        self.assertFalse(self.output.exists())


if __name__ == "__main__":
    unittest.main()
