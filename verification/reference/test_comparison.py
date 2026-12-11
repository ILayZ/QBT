import csv
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from compare_cli import check_outputs, stamp
from next_open import D, Bar, Plan, interpret


class ComparisonTests(unittest.TestCase):
    def test_detects_corrupted_cli_artifacts(self):
        plan = Plan("DCA", D(100), D(20), D(".25"), D(".25"), D(5), D(25))
        trace = interpret(plan, [Bar(0, D(10), D(10)), Bar(3600, D(8), D(10))])["bars"]
        fill = dict(strategy="DCA", signal_time=stamp(0), execution_time=stamp(3600), side="buy",
                    status="filled", price="10", quantity="2", fee="5", cash="75")
        with TemporaryDirectory() as tmp:
            work = Path(tmp)
            (work / "equity.json").write_text(json.dumps({
                "timestamps": [stamp(0), stamp(3600)], "portfolios": [{"name": "DCA", "values": [100, 95]}]
            }))
            for defect, orders in {
                "baseline": [fill],
                "early fill": [dict(fill, execution_time=stamp(0))],
                "omitted fee": [dict(fill, fee="0")],
                "duplicated execution": [fill, fill],
                "incorrect balance": [dict(fill, cash="80")],
                "nonfinite quantity": [dict(fill, quantity="NaN")],
            }.items():
                with self.subTest(defect=defect):
                    with (work / "orders.csv").open("w", newline="") as stream:
                        writer = csv.DictWriter(stream, fieldnames=fill)
                        writer.writeheader()
                        writer.writerows(orders)
                    if defect == "baseline":
                        check_outputs(plan, trace, work)
                    else:
                        with self.assertRaises((AssertionError, ValueError)):
                            check_outputs(plan, trace, work)
