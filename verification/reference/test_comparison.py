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
            valid_values = [100, 95]
            for defect, orders, values in (
                ("baseline", [fill], valid_values),
                ("early fill", [dict(fill, execution_time=stamp(0))], valid_values),
                ("omitted fee", [dict(fill, fee="0")], valid_values),
                ("duplicated execution", [fill, fill], valid_values),
                ("incorrect balance", [dict(fill, cash="80")], valid_values),
                ("nonfinite quantity", [dict(fill, quantity="NaN")], valid_values),
                ("shifted equity", [fill], [100, 96]),
                ("missing trailing equity", [fill], [100]),
            ):
                with self.subTest(defect=defect):
                    (work / "equity.json").write_text(json.dumps({
                        "version": 1, "timestamps": [stamp(0), stamp(3600)],
                        "portfolios": [{"name": "DCA", "values": values}],
                    }))
                    with (work / "orders.csv").open("w", newline="") as stream:
                        writer = csv.DictWriter(stream, fieldnames=fill)
                        writer.writeheader()
                        writer.writerows(orders)
                    if defect == "baseline":
                        check_outputs(plan, trace, work)
                    else:
                        with self.assertRaises((AssertionError, ValueError)):
                            check_outputs(plan, trace, work)

    def test_no_order_artifacts_still_require_valid_schema(self):
        plan = Plan("DCA", D(1), D(1), D(0), D(0), D(1), D(1))
        trace = interpret(plan, [Bar(0, D(10), D(10))])["bars"]
        header = "strategy,signal_time,execution_time,side,status,price,quantity,fee,cash\n"
        curve = {"name": "DCA", "values": [1]}
        equity = {"version": 1, "timestamps": ["1970-01-01T00:00:00Z"], "portfolios": [curve]}
        with TemporaryDirectory() as tmp:
            work = Path(tmp)
            for defect, ledger, changes in (
                ("missing header", "", {}),
                ("wrong header", "status,cash\n", {}),
                ("unknown version", header, {"version": 2}),
                ("missing zone", header, {"timestamps": ["1970-01-01T00:00:00"]}),
                ("sub-microsecond drift", header, {"timestamps": ["1970-01-01T00:00:00.000000001Z"]}),
                ("extra portfolio", header, {"portfolios": [curve, dict(curve, name="unexpected")]}),
                ("boolean equity", header, {"portfolios": [dict(curve, values=[True])]}),
                ("string equity", header, {"portfolios": [dict(curve, values=["1"])]}),
            ):
                with self.subTest(defect=defect):
                    (work / "orders.csv").write_text(ledger)
                    (work / "equity.json").write_text(json.dumps(equity | changes))
                    with self.assertRaises((AssertionError, ValueError)):
                        check_outputs(plan, trace, work)
