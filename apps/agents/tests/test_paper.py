import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from apps.agents.paper import InvalidInput, ScriptedProvider, Settings, read_bars, replay_paper, run_paper

ROOT = Path(__file__).resolve().parents[3]
EXAMPLES = ROOT / "apps" / "agents" / "examples"
BARS = EXAMPLES / "bars.csv"
DECISIONS = EXAMPLES / "decisions.json"


def events(journal: bytes) -> list[dict]:
    return [json.loads(line) for line in journal.splitlines()]


def cli(*args: str | Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "apps.agents", *(str(arg) for arg in args)],
        cwd=ROOT, capture_output=True, check=False,
    )


class OfflinePaperTests(unittest.TestCase):
    def setUp(self):
        self.bars, self.digest = read_bars(BARS)
        self.settings = Settings.from_values("BTC-USD", "1000", "0.5")
        self.script = ScriptedProvider.from_values(json.loads(DECISIONS.read_bytes()), len(self.bars))

    def test_next_open_long_only_risk_cap_and_expiry(self):
        records = events(run_paper(self.bars, self.digest, self.settings, self.script))
        self.assertTrue(all(item["schema_version"] == 1 for item in records))
        self.assertEqual(list(range(len(records))), [item["seq"] for item in records])
        self.assertEqual(
            [
                (1, "paper-0", "buy", "20", "25", "500"),
                (3, "paper-2", "sell", "20", "20", "900"),
            ],
            [
                (item["bar"], item["client_id"], item["side"], item["quantity"], item["price"], item["cash_after"])
                for item in records if item["event"] == "paper_fill"
            ],
        )
        self.assertTrue(any(item.get("reason") == "max_weight_exceeded" for item in records))
        self.assertEqual(
            [("paper-4", "no_next_bar")],
            [(item["client_id"], item["reason"]) for item in records if item["event"] == "order_expired"],
        )
        self.assertEqual(("900", "0", "900"), tuple(records[-1][f] for f in ("cash", "quantity", "equity")))

    def test_future_bar_is_not_in_agent_snapshot(self):
        observed = []

        class Spy:
            def propose(self, snapshot):
                observed.append((snapshot.bar_index, snapshot.closed_bar.close, snapshot.cash, snapshot.quantity))
                self_fields = set(vars(snapshot))
                if self_fields != {"symbol", "bar_index", "closed_bar", "cash", "quantity", "equity"}:
                    raise AssertionError(f"unexpected snapshot fields {self_fields}")
                return {"action": "target_weight", "weight": "0.5"} if snapshot.bar_index == 0 else {"action": "hold"}

        run_paper(self.bars, self.digest, self.settings, Spy())
        self.assertEqual((0, 20, 1000, 0), observed[0])
        self.assertEqual((1, 30, 500, 20), observed[1])

    def test_recorded_intents_replay_without_provider_and_reject_tampering(self):
        journal = run_paper(self.bars, self.digest, self.settings, self.script)
        with patch.object(ScriptedProvider, "propose", side_effect=AssertionError("provider called during replay")):
            self.assertEqual(journal, replay_paper(self.bars, self.digest, journal))
        changed = journal.replace(b'"equity":"1100"', b'"equity":"1101"')
        self.assertNotEqual(journal, changed)
        with self.assertRaisesRegex(InvalidInput, "canonical events"):
            replay_paper(self.bars, self.digest, changed)
        with self.assertRaisesRegex(InvalidInput, "bar dataset"):
            replay_paper(self.bars, "different", journal)

    def test_external_digest_rejects_an_independently_replayable_rewrite(self):
        from hashlib import sha256

        original = run_paper(self.bars, self.digest, self.settings, self.script)
        changed_settings = Settings.from_values("BTC-USD", "2000", "0.5")
        rewritten = run_paper(self.bars, self.digest, changed_settings, self.script)
        self.assertEqual(replay_paper(self.bars, self.digest, rewritten), rewritten)
        with tempfile.TemporaryDirectory() as tmp:
            journal = Path(tmp) / "journal.jsonl"
            journal.write_bytes(rewritten)
            args = ("replay", "--bars", BARS, "--journal", journal, "--expected-journal-sha256")
            bad = cli(*args, sha256(original).hexdigest())
            self.assertEqual((bad.returncode, bad.stdout), (2, b""))
            self.assertIn(b"externally supplied SHA-256", bad.stderr)
            valid = cli(*args, sha256(rewritten).hexdigest())
            self.assertEqual((valid.returncode, valid.stdout), (0, rewritten))

    def test_malformed_replay_is_invalid_input(self):
        for raw in (b"\xff", b"{\n"):
            with self.subTest(raw=raw), self.assertRaisesRegex(InvalidInput, "invalid journal JSONL"):
                replay_paper(self.bars, self.digest, raw)

    def test_cli_rejects_oversized_input_before_parsing(self):
        with tempfile.TemporaryDirectory() as tmp:
            large = Path(tmp) / "large"
            with large.open("wb") as file:
                file.truncate(33 * 1024 * 1024)
            args = ("run", "--symbol", "BTC-USD")
            for command, label in (
                ((*args, "--bars", large, "--decisions", DECISIONS), b"bars CSV"),
                ((*args, "--bars", BARS, "--decisions", large), b"decisions JSON"),
                (("replay", "--bars", BARS, "--journal", large), b"journal"),
            ):
                with self.subTest(label=label):
                    result = cli(*command)
                    self.assertEqual((result.returncode, result.stdout), (2, b""))
                    self.assertIn(label + b" exceeds the input size limit", result.stderr)

    def test_fractional_quantity_floors_and_cannot_overdraw(self):
        settings = Settings.from_values("XYZ-USD", "1", "1")
        script = ScriptedProvider.from_values(
            [{"action": "target_weight", "weight": "1"}, *([{"action": "hold"}] * 4)], len(self.bars)
        )
        records = events(run_paper(self.bars, self.digest, settings, script))
        fill = next(item for item in records if item["event"] == "paper_fill")
        self.assertEqual(("0.04", "0"), (fill["quantity"], fill["cash_after"]))
        settings = Settings.from_values("XYZ-USD", "1.01", "0.33333333")
        script = ScriptedProvider.from_values(
            [{"action": "target_weight", "weight": "0.33333333"}, *([{"action": "hold"}] * 4)], len(self.bars)
        )
        records = events(run_paper(self.bars, self.digest, settings, script))
        fill = next(item for item in records if item["event"] == "paper_fill")
        self.assertEqual(("0.01346666", "0.6733335"), (fill["quantity"], fill["cash_after"]))

    def test_cli_round_trip_and_malformed_inputs_are_fail_closed(self):
        cmd = ("run", "--bars", BARS, "--decisions", DECISIONS, "--symbol", "BTC-USD")
        first, second = cli(*cmd), cli(*cmd)
        self.assertEqual(0, first.returncode, first.stderr)
        self.assertEqual(first.stdout, second.stdout)
        with tempfile.TemporaryDirectory() as tmp:
            journal = Path(tmp) / "journal.jsonl"
            journal.write_bytes(first.stdout)
            replayed = cli("replay", "--bars", BARS, "--journal", journal)
            self.assertEqual(0, replayed.returncode, replayed.stderr)
            self.assertEqual(first.stdout, replayed.stdout)
            invalid = Path(tmp) / "invalid.json"
            decisions = json.loads(DECISIONS.read_bytes())
            decisions[-1] = {"action": "target_weight", "weight": 0.25}
            invalid.write_text(json.dumps(decisions), encoding="utf-8")
            bad_run = cli("run", "--bars", BARS, "--decisions", invalid, "--symbol", "BTC-USD")
            self.assertEqual(2, bad_run.returncode)
            self.assertIn(b"fixed-point decimal string", bad_run.stderr)
            self.assertEqual(b"", bad_run.stdout)
            invalid_bars = Path(tmp) / "invalid.csv"
            invalid_bars.write_text(
                "timestamp,open,close\n2026-01-01T01:00:00+01:00,1,1\n2026-01-01T00:00:00Z,1,1\n",
                encoding="utf-8",
            )
            bad_bars = cli("run", "--bars", invalid_bars, "--decisions", DECISIONS, "--symbol", "BTC-USD")
            self.assertEqual(2, bad_bars.returncode)
            self.assertIn(b"timestamps must strictly increase", bad_bars.stderr)
            self.assertEqual(b"", bad_bars.stdout)


if __name__ == "__main__":
    unittest.main()
