import json
import unittest
from datetime import datetime
from pathlib import Path
from decimal import Decimal as D

from liquidity import Candle, Policy, simulate


def candles(rows):
    return [Candle(i * 3600, D(o), D(c), D(v)) for i, (o, c, v) in enumerate(rows)]


class LiquidityTests(unittest.TestCase):
    def test_shared_fifo_trade_fixture(self):
        fixture = json.loads(Path(__file__).with_name("fifo_v3.json").read_text())
        bars = [Candle(int(datetime.fromisoformat(b["timestamp"].replace("Z", "+00:00")).timestamp()),
                       D(b["open"]), D(b["close"]), D(b["volume"])) for b in fixture["bars"]]
        policy = Policy(3, 2)
        self.assertEqual(policy.as_json(), fixture["execution"])
        states, _, closed = simulate(bars, policy)
        self.assertEqual(closed, [D(str(t["pnl"])) for t in fixture["trades"]])
        self.assertEqual(states[-1]["position"], 0)
        self.assertEqual(states[-1]["realized"], D("-4.5"))
        self.assertEqual(states[-1]["cash"], D("251.5"))

    def test_fifo_partial_sale(self):
        # Buy 2 at 8, then 1 at 16. Sell one unit at 12 using the first lot's
        # fee-inclusive basis 9. Net proceeds 10.5, realized gain 1.5.
        bars = candles([(8, 9, 8), (8, 9, 8), (16, 15, 2), (12, 12, 2)])
        states, events, closed = simulate(bars, Policy(3, 2))
        self.assertEqual(closed, [D("1.5")])
        self.assertEqual([e["status"] for e in events], ["filled", "filled", "partial"])
        last = states[-1]
        self.assertEqual((last["cash"], last["position"], last["equity"]), (D("230.5"), 2, D("254.5")))
        self.assertEqual(last["unrealized"], -3)
        self.assertEqual((last["pending"].side, last["pending"].remaining), ("sell", 2))

    def test_opposite_signal_priority(self):
        bars = candles([(8, 9, 2), (8, 7, 2), (8, 8, 0)])
        for version, expected in [(1, ["partial", "filled"]), (2, ["partial", "cancelled", "filled"]),
                                  (3, ["partial", "cancelled", "filled"])]:
            with self.subTest(version=version):
                states, events, _ = simulate(bars, Policy(version, 2))
                self.assertEqual([e["status"] for e in events], expected)
                self.assertEqual(states[-1]["position"], 2 if version == 1 else 0)

    def test_minimum_scope_controls_partial_fill_and_unfillable_remainder(self):
        bars = candles([(8, 9, 1), (8, 8, 3), (8, 8, 2)])
        for fill_scope, statuses in [(False, ["partial", "filled"]), (True, ["partial", "expired"])]:
            policy = Policy(3, carry=2, minimum=D(8), fill_minimum=fill_scope)
            _, events, _ = simulate(bars, policy)
            self.assertEqual([e["status"] for e in events], statuses)
            self.assertEqual(events[0]["execution_time"], 7200 if fill_scope else 3600)

    def test_expiry_counts_zero_volume_opens(self):
        bars = candles([(8, 9, 0), (8, 8, 0), (8, 8, 0)])
        for carry in (0, 1):
            states, events, _ = simulate(bars, Policy(1, carry))
            self.assertEqual([(e["status"], e["signal_time"], e["execution_time"]) for e in events],
                             [("expired", 0, (1 + carry) * 3600)])
            self.assertIsNone(states[-1]["pending"])
