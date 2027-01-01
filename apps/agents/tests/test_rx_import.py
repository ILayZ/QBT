import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory

from apps.agents.rx_import import InvalidBundle, main, normalize

START = "2024-01-01T00:00:00Z"
MID = "2024-01-02T00:00:00Z"
END = "2024-02-01T00:00:00Z"
SECRET = "SYNTHETIC_PRIVATE_ID"


def leg(amount, currency="EUR", account="revolut_x"):
    return {"currency": currency, "amount": amount, "account": {"type": account, "crypto_address": SECRET}}


def movement(num, kind, source, destination, status="completed"):
    return dict(id=SECRET + str(num), type=kind, created_date=MID, processed_date=END,
                status=status, source=source, destination=destination)


def page(rows, cursor="", more=""):
    return dict(cursor=cursor, data=rows, metadata={"next_cursor": more})


def window(account, left, right, count, pages):
    return dict(account=account, start=left, end=right, expected_count=count, pages=pages)


def sample():
    app = leg("3.10", account="revolut")
    coin = leg("0.001", "BTC")
    internal = movement(1, "send", leg("1"), leg("1"))
    internal["transfer_id"] = "pair"
    topup = movement(2, "receive", app, leg("4", "USD"))
    buy = movement(3, "buy", leg("4", "USD"), dict(coin, fee="0.00001", fee_currency="BTC"))
    rows = [internal, topup, buy, movement(4, "buy", app, coin),
            movement(5, "reward", None, coin), movement(6, "receive", app, leg("3.10"), "reverted"),
            movement(7, "receive", leg("2", "SOL", "external_crypto"), leg("2", "SOL")),
            movement(8, "send", leg("1"), leg("1", account="revolut")),
            movement(9, "stake", coin, None), movement(10, "buy", app, coin, "pending")]
    return dict(schema="rx-import-v1", start=START, cutoff=END, opening={"ETH": "1.20"}, accounts=[0, 65],
                windows=[window(0, START, MID, 10, [page(rows[:5], more="next"), page(rows[5:], "next")]),
                         window(0, MID, END, 10, [page(deepcopy(rows))]),
                         window(65, START, END, 1, [page([dict(internal, type="receive")])])],
                statements=[dict(month="2024-02", kind="deposit", currency="EUR", amount="6.20")])


class ImportTest(unittest.TestCase):
    def test_exact_flows_reconciliation_and_permutation(self):
        bundle = sample()
        flows, rows, audit = normalize(bundle)
        self.assertEqual(len(rows), 11)
        self.assertEqual([(x["kind"], x["currency"], x["amount"]) for x in flows],
                         [("opening", "ETH", "1.2"), ("deposit", "EUR", "3.1"),
                          ("deposit", "EUR", "3.1"), ("deposit", "SOL", "2"), ("withdrawal", "EUR", "1")])
        self.assertEqual(flows[1]["available_at"], "2024-02-01T00:00:00.000000Z")
        self.assertEqual(audit[1]["residual"], "0.0")
        self.assertIsNone(audit[0]["residual"])
        self.assertEqual(next(r for r in rows if r["classification"] == "trade")["destination"]["fee"], "0.00001")
        self.assertNotIn(SECRET, json.dumps([flows, audit]))
        self.assertTrue(all(set(f) == {"available_at", "kind", "currency", "amount"} for f in flows))
        bundle["windows"].reverse()
        for w in bundle["windows"]:
            w["pages"].reverse()
            for p in w["pages"]:
                p["data"].reverse()
        self.assertEqual(normalize(bundle), (flows, rows, audit))

    def test_bad_windows_or_records(self):
        for fault in ("missing", "truncated", "conflict", "classification", "gap", "transfer", "precision"):
            with self.subTest(fault=fault), self.assertRaises(InvalidBundle):
                bundle = sample()
                w, duplicate, other = bundle["windows"]
                if fault == "missing":
                    w["pages"].pop()
                if fault == "truncated":
                    w["pages"][1]["data"].pop()
                    w["is_complete"] = True
                if fault == "conflict":
                    duplicate["pages"][0]["data"][0]["status"] = "failed"
                if fault == "classification":
                    other["pages"][0]["data"][0]["type"] = "reward"
                if fault == "gap":
                    duplicate["start"] = END
                if fault == "transfer":
                    other["pages"][0]["data"][0]["transfer_id"] = "other"
                if fault == "precision":
                    bundle["opening"]["ETH"] = 1.2
                normalize(bundle)

    def test_cli_redaction_and_status(self):
        for scenario, code in (("valid", 0), ("bad", 2), ("residual", 3)):
            with self.subTest(scenario=scenario), TemporaryDirectory() as temp:
                src, dst = Path(temp, SECRET), Path(temp, "out")
                data = sample()
                if scenario == "bad":
                    data["accounts"] = [SECRET]
                if scenario == "residual":
                    data["statements"][0]["amount"] = "1"
                src.write_text(json.dumps(data), encoding="utf-8")
                log = io.StringIO()
                with redirect_stdout(log), redirect_stderr(log):
                    self.assertEqual(main([src, dst]), code)
                self.assertNotIn(SECRET, log.getvalue())
                self.assertEqual((dst / "funding.jsonl").exists(), code == 0)
                if code == 0:
                    self.assertNotIn(SECRET, (dst / "funding.jsonl").read_text())
                    self.assertNotIn(SECRET, (dst / "reconciliation.jsonl").read_text())
