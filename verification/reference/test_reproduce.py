import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from reproduce import run_checked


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

            with self.assertRaisesRegex(RuntimeError, "case 17"):
                run_checked(check, [1, 2, 3, 4, 5], work, "case 17", evidence)
            [saved] = evidence.iterdir()
            self.assertEqual(json.loads((saved / "case.json").read_text())["shortest_reproducing_prefix"], 4)
            self.assertEqual(json.loads((saved / "original/bars.json").read_text()), [1, 2, 3, 4, 5])
            self.assertEqual(json.loads((saved / "prefix/bars.json").read_text()), [1, 2, 3, 4])
