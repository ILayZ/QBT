import unittest
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

from apps.agents.lab_rx_protocol import SPEC, cash_at, daily_budget, first_open, prepare, protocol, utc

START = "2026-12-30T00:00:00Z"
SLOT = "2026-12-31T00:00:00Z"
END = "2027-01-01T00:13:46.123456Z"


def row(at, amount="1", kind="deposit", currency="EUR"):
    return {"available_at": at, "kind": kind, "amount": amount, "currency": currency}


def window(*rows, end=END, quote=lambda *_: None):
    return prepare(rows, earliest_event=START, balance_metadata={"timestamp": end}, quote=quote)


class ReplayProtocolTest(unittest.TestCase):
    def test_freeze(self):
        self.assertEqual(protocol()["version"], "qbt-rx-eur-v1")
        with TemporaryDirectory() as tmp:
            candidate = Path(tmp) / "protocol.json"
            candidate.write_bytes(SPEC.read_bytes().replace(b'"stress": 2', b'"stress": 1'))
            with self.assertRaises(ValueError):
                protocol(candidate)

    def test_irregular_clock_and_prefix(self):
        receipt = "2026-12-30T23:59:59.999Z"
        self.assertEqual(first_open(utc(receipt)), utc(SLOT))
        self.assertEqual(first_open(utc(SLOT)), utc(SLOT) + timedelta(hours=1))
        for future in ("1", "2000"):
            replay = window(row(END, future), row(SLOT, "0.5"), row(receipt, "2"), row(START, "1", "opening"))
            self.assertEqual(replay.cutoff, utc(END))
            self.assertEqual(daily_budget(cash_at(replay, utc(SLOT)), utc(SLOT)), Decimal("3.5"))
            self.assertEqual(cash_at(replay, replay.cutoff), Decimal("3.5") + Decimal(future))
            self.assertGreater(first_open(replay.cutoff), replay.cutoff)

    def test_budget(self):
        self.assertEqual(daily_budget(Decimal(0), utc(SLOT)), 0)
        self.assertEqual(daily_budget(Decimal(9), utc(SLOT)), 5)
        with self.assertRaises(ValueError):
            daily_budget(Decimal(-1), utc(SLOT))
        with self.assertRaises(ValueError):
            daily_budget(Decimal(1), utc(END))

    def test_funding_is_not_profit(self):
        replay = window(
            row(START, "10"),
            row(SLOT, "1", currency="X"),
            row(END, "4", "withdrawal"),
            quote=lambda _, at: (Decimal("2.50"), at),
        )
        self.assertEqual(replay.flows[1].native, 1)
        self.assertEqual(cash_at(replay, utc(SLOT)), Decimal("12.50"))
        terminal = cash_at(replay, replay.cutoff)
        self.assertEqual(terminal, Decimal("8.50"))
        self.assertEqual(terminal - sum(flow.eur for flow in replay.flows), 0)

    def test_missing_stale_or_future_mark(self):
        for mark in (None, (Decimal(1), utc(START)), (Decimal(1), utc(END)), (Decimal(0), utc(SLOT))):
            with self.assertRaises(ValueError):
                window(row(SLOT, currency="X"), quote=lambda *_, value=mark: value)

    def test_invalid_funding(self):
        for invalid in (
            row(SLOT, "-1"),
            row(SLOT, "NaN"),
            row(SLOT, kind="opening"),
            row(SLOT, kind="reward"),
            row("2027-01-01T00:13:46.123457Z"),
            {**row(SLOT), "future_trade": "buy"},
        ):
            with self.assertRaises(ValueError):
                window(invalid)
        with self.assertRaises(ValueError):
            window(row(SLOT), end=SLOT)

    def test_exact_funding_across_large_balances_and_dust(self):
        amount = "123456789012345678901234.567891234567891234567891"
        dust = "0.000000000000000000000001"
        replay = window(
            row(START, amount, "opening", "X"),
            row(SLOT, dust),
            row(END, amount, "withdrawal", "X"),
            quote=lambda _, at: (Decimal("1.25"), at),
        )
        self.assertEqual(replay.flows[0].eur, Decimal("154320986265432098626543.20986404320986404320986375"))
        self.assertEqual(cash_at(replay, replay.cutoff), Decimal(dust))
