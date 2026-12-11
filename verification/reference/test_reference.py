import unittest
from dataclasses import replace

from next_open import D, Bar, Plan, interpret

PLAN = Plan("DCA", D(100), D(20), D(".25"), D(".25"), D(5), D(25))
BARS = [Bar(hour * 3600, D(8), D(10)) for hour in (21, 22, 23, 24, 25)]


class ReferenceTests(unittest.TestCase):
    def test_book_and_mark_each_close(self):
        rows = interpret(PLAN, BARS)["bars"]
        # Price 8 * 1.25 = 10. Buy 2 units for 20 + 5, then 0.5 for 5 + 1.25.
        self.assertEqual([r["cash"] for r in rows], [100, 75, D("68.75"), D("43.75"), D("37.50")])
        self.assertEqual([r["position"] for r in rows], [0, 2, D("2.5"), D("4.5"), 5])
        self.assertEqual([r["equity"] for r in rows], [100, 95, D("93.75"), D("88.75"), D("87.50")])
        self.assertIsNone(rows[0]["order"])
        self.assertEqual(rows[1]["order"]["signal_time"], BARS[0].timestamp)
        self.assertEqual(rows[-1]["pending"], BARS[-1].timestamp)

    def test_rejections_do_not_debit(self):
        for changes, index, status, cash in [
            (dict(include_fees=True), 2, "daily_limit", 75),
            (dict(minimum=D(6)), 2, "below_min_notional", 75),
            (dict(capital=D(24)), 1, "insufficient_cash", 24),
        ]:
            with self.subTest(status=status):
                row = interpret(replace(PLAN, **changes), BARS)["bars"][index]
                self.assertEqual(row["order"]["status"], status)
                self.assertEqual((row["cash"], row["order"]["quantity"], row["order"]["fee"]), (cash, 0, 0))

    def test_dip_reserve_warmup_and_rollover(self):
        bars = [replace(b, close=D(c)) for b, c in zip(BARS, [10, 9, 8, 7, 6], strict=True)]
        rows = interpret(replace(PLAN, strategy="DipDCA"), bars)["bars"]
        self.assertEqual([r["reserve"] for r in rows], [20, 20, 0, 0, 0])
        self.assertEqual([r["cash"] for r in rows], [100, 100, 80, 60, 60])
        self.assertEqual(rows[-1]["order"]["status"], "empty_reserve")

    def test_prefix_independence(self):
        # A late peak must not affect earlier dip decisions. Include both buys and holds.
        bars = [replace(b, close=D(c)) for b, c in zip(BARS, [10, 9, 12, 8, 40], strict=True)]
        for strategy in ("DCA", "DipDCA"):
            plan = replace(PLAN, strategy=strategy, interval=2)
            trace = interpret(plan, bars)["bars"]
            self.assertTrue(any(row["order"] is not None for row in trace))
            self.assertTrue(any(row["pending"] is None for row in trace))
            for end in range(1, len(bars) + 1):
                self.assertEqual(trace[:end], interpret(plan, iter(bars[:end]))["bars"])


if __name__ == "__main__":
    unittest.main()
