import csv
import hashlib
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from compare_cli import LEDGER_FIELDS, check_trace, stamp
from reproduce import UnlocalizedDivergence, cli_identity, run_checked


class ReproducerTests(unittest.TestCase):
    def test_saves_first_prefix_with_original_divergence(self):
        with TemporaryDirectory() as tmp:
            work = Path(tmp) / "work"
            work.mkdir()
            evidence = Path(tmp) / "failures"

            def check(bars):
                (work / "bars.json").write_text(json.dumps(bars))
                if len(bars) == 2:
                    raise AssertionError("different mismatch")
                if 4 in bars:
                    raise AssertionError("incorrect fee")

            cli = Path(tmp) / "qbt"
            cli.write_bytes(b"fixture binary")
            identity = cli_identity(cli)
            with self.assertRaisesRegex(RuntimeError, "case 17"):
                run_checked(check, [1, 2, 3, 4, 5], work, "case 17", evidence, binary=identity)
            [saved] = evidence.iterdir()
            report = json.loads((saved / "case.json").read_text())
            self.assertEqual(report["shortest_reproducing_prefix"], 4)
            self.assertEqual(report["binary"]["sha256"], hashlib.sha256(b"fixture binary").hexdigest())
            self.assertEqual(json.loads((saved / "original/bars.json").read_text()), [1, 2, 3, 4, 5])
            self.assertEqual(json.loads((saved / "prefix/bars.json").read_text()), [1, 2, 3, 4])

    def test_different_missing_ledger_event_does_not_match(self):
        with TemporaryDirectory() as tmp:
            work = Path(tmp) / "work"
            work.mkdir()
            evidence = Path(tmp) / "failures"
            def ev(time):
                return dict(execution_time=time, signal_time=time - 3600, side="buy", status="filled")

            def check(bars):
                with (work / "orders.csv").open("w") as stream:
                    csv.DictWriter(stream, fieldnames=LEDGER_FIELDS).writeheader()
                (work / "equity.json").write_text(json.dumps({
                    "version": 1, "portfolios": [{"name": "DCA", "values": []}], "timestamps": [],
                }))
                check_trace("DCA", [], [ev(bars[-1] if len(bars) < 3 else bars[2])], work)

            bars = [0, 3600, 7200, 10800]
            with self.assertRaisesRegex(RuntimeError, stamp(7200).replace("+", r"\+")):
                run_checked(check, bars, work, "missing event", evidence)
            [saved] = evidence.iterdir()
            self.assertEqual(json.loads((saved / "case.json").read_text())["shortest_reproducing_prefix"], 3)

    def test_aggregate_divergence_keeps_original_only(self):
        with TemporaryDirectory() as tmp:
            work = Path(tmp) / "work"
            work.mkdir()
            evidence = Path(tmp) / "failures"
            attempts = []

            def check(bars):
                attempts.append(len(bars))
                raise UnlocalizedDivergence("FIFO trade count: expected 1, got 2")

            with self.assertRaisesRegex(RuntimeError, "FIFO trade count"):
                run_checked(check, [1, 2, 3], work, "summary", evidence)
            [saved] = evidence.iterdir()
            self.assertEqual(attempts, [3])
            self.assertTrue((saved / "original").is_dir())
            self.assertFalse((saved / "prefix").exists())
