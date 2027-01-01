import os
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from apps.agents.lab_rx_actual import replay
from apps.agents.lab_rx_market import MarketData
from apps.agents.paper import json_bytes, load_json

START = "2027-01-01T10:00:00Z"
CUTOFF = "2027-01-01T10:50:00Z"
MARKET = {
    "schema": "qbt.rx.market.v1",
    "series": [{
        "asset": "BTC", "quote": "EUR", "venue": "synthetic", "source": "synthetic",
        "license": "synthetic", "kind": "venue", "convention": "snapshot", "precision": 2,
        "listed": START, "delisted": None, "cadence": 3600, "outages": [],
        "rows": [{"at": START, "available": START, "mid": "50", "bid": None, "ask": None}],
    }],
    "schedules": [],
}


def at(minute):
    return f"2027-01-01T10:{minute:02}:00Z"


def leg(amount, asset="EUR", account="revolut_x", **values):
    return {"currency": asset, "amount": amount, "account": {"type": account}, **values}


def movement(event_id, kind, src, dst, minute, *, order=None, status="completed"):
    return {"id": event_id, "type": kind, "source": src, "destination": dst, "status": status,
            "created_date": at(minute - 1), "processed_date": at(minute), "order_id": order}


def fixture(rows, balances):
    bundle = {
        "schema": "rx-import-v1", "start": START, "cutoff": CUTOFF, "accounts": [0], "opening": {},
        "windows": [{"account": 0, "start": START, "end": CUTOFF, "expected_count": len(rows),
                     "pages": [{"cursor": "", "data": rows, "metadata": {"next_cursor": ""}}]}],
    }
    evidence = {"schema": "qbt.rx.actual.evidence.v1", "balance_metadata": {"timestamp": CUTOFF},
                "balances": balances}
    return bundle, evidence


def sample():
    rows = [
        movement("cash", "receive", leg("100", account="revolut"), leg("100"), 5),
        movement("net", "buy", leg("50"), leg("0.99", "BTC", fee="0.01", fee_currency="BTC"), 11, order="partial"),
        movement("stake", "stake", leg("0.5", "BTC"), None, 15),
        movement("unstake", "un_stake", None, leg("0.25", "BTC"), 20),
        movement("reward", "reward", None, leg("0.03", "BTC"), 25),
        movement("reject", "buy", leg("50"), leg("1", "BTC"), 32, order="rejected", status="failed"),
        movement("debit", "send", leg("2", fee="0.1", fee_currency="EUR"), leg("2", account="revolut"), 40),
    ]
    bundle, evidence = fixture(rows, {"EUR": "47.9", "BTC": "1.02"})
    evidence.update(
        movements=[
            {"account": 0, "id": "net", "destination_fee": "included", "debit_bucket": "reserved"},
            {"account": 0, "id": "unstake", "unlock_at": at(30)},
            {"account": 0, "id": "debit", "source_fee": "separate"},
        ],
        orders=[
            {"id": "partial", "status": "cancelled", "side": "buy", "base": "BTC", "quote": "EUR",
             "quantity": "2", "fills": [
                 {"id": "one", "at": at(10), "movement": {"account": 0, "id": "net"},
                  "base_units": "0.5", "quote_units": "25"},
                 {"id": "two", "at": at(11), "movement": {"account": 0, "id": "net"},
                  "base_units": "0.5", "quote_units": "25"},
             ]},
            {"id": "rejected", "status": "rejected", "side": "buy", "base": "BTC", "quote": "EUR",
             "quantity": "1", "fills": []},
        ],
        reservations=[
            {"order": "partial", "asset": "EUR", "amount": "75", "action": "reserve", "at": at(8)},
            {"order": "partial", "asset": "EUR", "amount": "25", "action": "release", "at": at(11)},
        ],
        dust_thresholds={"BTC": "1.03"},
        source_marks={"BTC": {"at": at(45), "available_at": at(46), "quote": "EUR", "price": "51"}},
    )
    return bundle, evidence


class ActualTest(unittest.TestCase):
    def setUp(self):
        work = TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.work = Path(work.name)
        self.market_path = self.work / "market.json"
        self.market_path.write_bytes(json_bytes(MARKET))
        self.market = MarketData.load(self.market_path)

    def test_partial_fill_embedded_fee_delayed_unstake_and_reward(self):
        bundle, evidence = sample()
        report = replay(bundle, evidence, self.market)
        self.assertEqual(report["status"], "verified")
        self.assertEqual(report["balances"]["BTC"], {"available": "0.77", "reserved": "0", "staked": "0.25"})
        self.assertEqual(report["balances"]["EUR"]["available"], "47.9")
        self.assertEqual(report["dust"], {"BTC": "1.02"})
        partial, rejection = report["execution"]["orders"]
        self.assertEqual((partial["filled_units"], partial["unfilled_units"], partial["fill_count"]), ("1", "1", 2))
        self.assertEqual(partial["movement_reconciliation"][0]["status"], "matched")
        self.assertEqual(rejection["filled_units"], "0")
        self.assertNotIn("reject", [row.get("id") for row in report["events"]])
        movements = {row["id"]: row for row in report["events"]}
        self.assertEqual(movements["net"]["source"]["amount"], "50")
        self.assertEqual(movements["net"]["destination"]["amount"], "0.99")
        self.assertEqual(movements["unstake"]["unlock_at"], at(30))
        self.assertEqual(report["bridge"], {"opening": "0", "external_flows": "98", "marks": "0",
                                           "trade_settlement": "0", "rewards": "1.5", "costs": "-0.6",
                                           "ending": "98.9", "residual": "0"})
        self.assertEqual(report["fee_coverage"]["events_with_known_fees"], 2)
        self.assertEqual(report["mark_comparison"]["source_minus_common_eur"], "1.02")

    def test_private_cli_gap_blocks_and_preserves_audit(self):
        bundle, evidence = sample()
        evidence["balances"]["BTC"] = "2"
        paths = {name: self.work / (name + ".json") for name in ("bundle", "evidence", "out")}
        for name, value in (("bundle", bundle), ("evidence", evidence)):
            paths[name].write_bytes(json_bytes(value))
        result = subprocess.run(
            [sys.executable, "-m", "apps.agents.lab_rx_actual", "--bundle", str(paths["bundle"]),
             "--evidence", str(paths["evidence"]), "--market", str(self.market_path), "--out", str(paths["out"])],
            capture_output=True, check=False,
        )
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertNotIn(str(self.work).encode(), result.stderr)
        report = load_json(paths["out"].read_text())
        self.assertEqual(report["status"], "unverified")
        self.assertEqual(report["reconciliation"]["assets"]["BTC"]["residual"], "-0.98")
        self.assertEqual(report["bridge"]["external_flows"], "98")
        if os.name == "posix":
            self.assertEqual(paths["out"].stat().st_mode & 0o777, 0o600)

    def test_pure_contribution_keeps_nav_return_zero(self):
        rows = [movement("first", "receive", leg("10", account="revolut"), leg("10"), 5),
                movement("second", "receive", leg("7", account="revolut"), leg("7"), 40)]
        bundle, evidence = fixture(rows, {"EUR": "17"})
        report = replay(bundle, evidence, self.market)
        self.assertEqual(report["status"], "verified")
        self.assertEqual(report["flow_nav"][1]["pre_flow_eur"], report["flow_nav"][0]["post_flow_eur"])
        self.assertEqual(report["flow_nav"][1]["post_flow_eur"], report["nav"][-1]["nav_eur"])
        self.assertEqual(report["bridge"]["ending"], report["bridge"]["external_flows"])

    def test_material_gross_fill_residual_blocks_verified_actual(self):
        bundle, evidence = sample()
        evidence["orders"][0]["fills"][0]["quote_units"] = "5"
        report = replay(bundle, evidence, self.market)
        self.assertEqual(report["status"], "unverified")
        self.assertEqual(report["execution"]["absolute_fill_gap_eur"], "20")

    def test_order_release_cannot_unlock_staking_or_exceed_own_reservation(self):
        bundle, evidence = sample()
        evidence["movements"][1]["unlock_at"] = at(55)
        report = replay(bundle, evidence, self.market)
        self.assertEqual(report["balances"]["BTC"]["reserved"], "0.25")
        evidence["reservations"].append(
            {"order": "partial", "asset": "BTC", "amount": "0.25", "action": "release", "at": at(26)}
        )
        with self.assertRaises(ValueError):
            replay(bundle, evidence, self.market)
        evidence["reservations"].pop()
        evidence["reservations"][1]["amount"] = "26"
        with self.assertRaises(ValueError):
            replay(bundle, evidence, self.market)

    def test_rejected_order_cannot_reserve_and_missing_price_blocks_nav(self):
        bundle, evidence = sample()
        evidence["reservations"][0]["order"] = "rejected"
        with self.assertRaises(ValueError):
            replay(bundle, evidence, self.market)
        bundle, evidence = sample()
        evidence.pop("source_marks")
        empty = MarketData((), (), "synthetic", self.market.max_age)
        report = replay(bundle, evidence, empty)
        self.assertEqual(report["status"], "unverified")
        self.assertIsNone(report["nav"][-1]["nav_eur"])


if __name__ == "__main__":
    unittest.main()
