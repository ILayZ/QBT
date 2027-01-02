import copy
import subprocess
import sys
import tempfile
import unittest
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

from apps.agents.lab_rx_market import MarketData, stamp
from apps.agents.lab_rx_policies import RecurringSchedule, read_staking, simulate
from apps.agents.lab_rx_protocol import cash_at, daily_budget, prepare, utc
from apps.agents.paper import InvalidInput, json_bytes, load_json

START = utc("2026-12-26T00:00:00Z")
CUTOFF = utc("2027-01-01T02:00:00Z")
DAY = timedelta(days=1)


def receipt(at, value, currency="EUR", kind="deposit"):
    return {"available_at": stamp(at), "kind": kind, "currency": currency, "amount": str(value)}


def market_fixture(*, btc_minimum="1", fees="0", cross_only=False):
    series = []
    schedules = []
    for asset, quote, initial, later in (
        ("BTC", "USD" if cross_only else "EUR", 10, 20),
        ("ETH", "EUR", 5, 5),
        ("USD", "EUR", 1, 1),
    ):
        for convention in ("hourly_open", "hourly_close"):
            times = [START + timedelta(hours=hour) for hour in range((CUTOFF - START) // timedelta(hours=1) + 1)]
            series.append(
                {
                    "asset": asset,
                    "quote": quote,
                    "venue": "synthetic",
                    "source": "synthetic",
                    "license": "synthetic",
                    "kind": "venue",
                    "convention": convention,
                    "precision": 2,
                    "listed": stamp(START),
                    "delisted": None,
                    "cadence": 3600,
                    "outages": [],
                    "rows": [
                        {
                            "at": stamp(at),
                            "available": stamp(at),
                            "mid": str(initial if at < START + timedelta(hours=14) else later),
                            "bid": None,
                            "ask": None,
                        }
                        for at in times
                    ],
                }
            )
        schedules.append(
            {
                "asset": asset,
                "quote": quote,
                "venue": "synthetic",
                "version": "synthetic-costs",
                "effective": stamp(START),
                "available": stamp(START),
                "expires": None,
                "basis": "historical",
                "maker_bps": fees,
                "taker_bps": fees,
                "minimum": btc_minimum if asset == "BTC" else "1",
                "step": "0.1",
                "half_spread_bps": "0",
                "slippage_bps": "0",
                "fx_bps": "0",
                "fee_currency": "quote",
                "reject": False,
            }
        )
    return {"schema": "qbt.rx.market.v1", "series": series, "schedules": schedules}


def revision(at, known, budgets):
    return {
        "effective_at": stamp(at),
        "known_at": stamp(known),
        "evidence": "synthetic recurring settings",
        "legs": [
            {"asset": asset, "daily_eur": str(budget), "weekdays": list(range(7))} for asset, budget in budgets.items()
        ],
    }


def occurrence(at, asset, budget, *, kind="recurring", status="scheduled"):
    return {
        "at": stamp(at),
        "asset": asset,
        "budget_eur": str(budget),
        "kind": kind,
        "status": status,
        "evidence": "synthetic dated recurring record",
    }


class TestRxCorePolicies(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)

    def market(self, **kwargs):
        path = self.root / "market.json"
        path.write_bytes(json_bytes(market_fixture(**kwargs)))
        return MarketData.load(path)

    def window(self, funding, market):
        return prepare(
            funding,
            earliest_event=stamp(START),
            balance_metadata={"timestamp": stamp(CUTOFF)},
            quote=market.quote,
        )

    def schedule(self, revisions=(), history=()):
        return RecurringSchedule.read(
            {"schema": "qbt.rx.recurring-schedule.v1", "revisions": list(revisions), "history": list(history)}
        )

    def test_weekend_receipts_pool_before_open_and_cash_ends_at_net_funding(self):
        market = self.market(btc_minimum="10")
        window = self.window(
            [
                receipt(START + timedelta(hours=10, minutes=17), 5),
                receipt(START + timedelta(hours=10, minutes=39), 5),
                receipt(START + timedelta(hours=11), 3),
                receipt(START + timedelta(hours=13, minutes=30), 7),
            ],
            market,
        )
        result = simulate(window, market, self.schedule())["policies"]
        self.assertEqual(result["cash"]["terminal_marked_eur"], "20")
        self.assertEqual(result["cash"]["terminal_marked_eur"], str(cash_at(window, CUTOFF)))
        self.assertEqual(result["cash"]["earmarked_eur"], {})
        btc = result["btc-on-receipt"]
        attempts = [(row["execution_at"], row["budget_eur"], row["status"]) for row in btc["orders"]]
        self.assertEqual(
            attempts,
            [
                ("2026-12-26T11:00:00Z", "10", "filled"),
                ("2026-12-26T12:00:00Z", "3", "dust"),
                ("2026-12-26T13:00:00Z", "3", "dust"),
                ("2026-12-26T14:00:00Z", "10", "filled"),
            ],
        )
        self.assertEqual(btc["positions"], {"BTC": "1.5"})
        self.assertEqual(btc["cash_eur"], "0")
        self.assertEqual(btc["terminal_marked_eur"], "30")
        self.assertEqual(btc["funding_checkpoints"][2]["pre_flow_nav_eur"], "10")

    def test_daily_has_fixed_midnight_budget_and_unfunded_day(self):
        market = self.market()
        first = receipt(START + timedelta(hours=10, minutes=17), 9)
        future = receipt(START + 3 * DAY, 5)
        window = self.window([first, future], market)
        daily = simulate(window, market, self.schedule())["policies"]["daily-btc"]
        control = simulate(self.window([first], market), market, self.schedule())["policies"]["daily-btc"]
        self.assertEqual(daily["opportunities"][0]["status"], "unfunded")
        self.assertEqual(daily["orders"][:2], control["orders"][:2])
        self.assertEqual(daily["orders"][0]["execution_at"], "2026-12-27T01:00:00Z")
        self.assertEqual(daily["orders"][0]["budget_eur"], str(daily_budget(Decimal(9), START + DAY)))
        self.assertEqual(daily["orders"][0]["net_units"], "0.2")
        self.assertEqual(daily["orders"][1]["budget_eur"], "5")
        self.assertEqual(daily["orders"][2]["budget_eur"], "5")
        self.assertEqual(daily["cash_eur"], "0")
        self.assertEqual(daily["positions"], {"BTC": "0.7"})

    def test_split_residuals_and_monthly_rebalance_costs(self):
        market = self.market(fees="100")
        window = self.window([receipt(START, 30, kind="opening")], market)
        result = simulate(window, market, self.schedule())["policies"]
        split = result["btc-eth-70-30"]
        self.assertEqual([row["asset"] for row in split["orders"] if row["status"] == "filled"], ["BTC", "ETH"])
        self.assertEqual(split["positions"], {"BTC": "2", "ETH": "1.7"})
        self.assertEqual(split["cash_eur"], "1.215")
        self.assertEqual(split["earmarked_eur"], {"BTC": "0.8", "ETH": "0.415"})
        self.assertEqual(split["fees_by_currency"], {"EUR": "0.285"})
        self.assertEqual(split["terminal_marked_eur"], "49.715")
        monthly = result["btc-eth-70-30-monthly-rebalance"]
        trades = [row for row in monthly["orders"] if row["execution_at"] == "2027-01-01T01:00:00Z"]
        self.assertEqual([(trade["side"], trade["asset"]) for trade in trades[:2]], [("sell", "BTC"), ("buy", "ETH")])
        self.assertEqual([trade["fee"] for trade in trades[:2]], ["0.06", "0.055"])
        self.assertEqual(monthly["positions"], {"BTC": "1.7", "ETH": "2.8"})
        self.assertEqual(monthly["fees_by_currency"], {"EUR": "0.4"})
        self.assertEqual(monthly["terminal_marked_eur"], "49.6")

    def test_basket_uses_causal_revisions_prorates_and_ignores_actual(self):
        market = self.market()
        funding = [receipt(START, 4, kind="opening"), receipt(START + 2 * DAY, 5)]
        window = self.window(funding, market)
        revisions = [
            revision(START, START, {"BTC": 3, "ETH": 2}),
            revision(START + DAY, START + 2 * DAY, {"ETH": 5}),
        ]
        history = [
            occurrence(START + timedelta(hours=4), "BTC", 3, status="missed"),
            occurrence(START + timedelta(hours=4), "ETH", 2),
            occurrence(START + timedelta(hours=4), "ETH", 99, kind="manual"),
        ]
        result = simulate(window, market, self.schedule(revisions, history))
        basket = result["policies"]["current-dca"]
        self.assertEqual(
            [(row["asset"], row["reserved_eur"]) for row in basket["opportunities"][:2]],
            [("BTC", "2.4"), ("ETH", "1.6")],
        )
        self.assertEqual([row["asset"] for row in basket["opportunities"][2:5]], ["BTC", "ETH", "ETH"])
        self.assertEqual(result["matched"]["opportunities"][0]["planned_eur"], "5")
        self.assertEqual(result["matched"]["opportunities"][0]["btc_reserved_eur"], "4")
        historical = result["policies"]["current-dca-historical"]
        self.assertEqual([row["status"] for row in historical["opportunities"]], ["historical_miss", "reserved"])
        self.assertEqual(historical["orders"][0]["execution_at"], "2026-12-26T05:00:00Z")
        modified_history = copy.deepcopy(history)
        modified_history[-1]["budget_eur"] = "50000"
        modified_history.append(occurrence(START + DAY, "BTC", 45, kind="grid"))
        revised = simulate(window, market, self.schedule(revisions, modified_history))
        self.assertEqual(json_bytes(result), json_bytes(revised))
        with self.assertRaises(InvalidInput):
            self.schedule([dict(revisions[0], actual_discretionary_trades=[])], history)

    def test_matched_btc_requires_direct_open_even_when_cross_can_trade(self):
        action = revision(START, START, {"ETH": 5})
        direct = self.market()
        case = [receipt(START, 35, kind="opening")]
        result = simulate(self.window(case, direct), direct, self.schedule([action]))
        self.assertEqual(result["matched"]["status"], "comparable")
        self.assertTrue(
            all(
                len(item["direct_btc_eur_open"]["legs"]) == 1
                for item in result["matched"]["opportunities"]
                if item["direct_btc_eur_open"]
            )
        )
        crossed = self.market(cross_only=True)
        self.assertEqual(crossed.trade("BTC", START + timedelta(hours=1), Decimal(5)).status, "filled")
        result = simulate(self.window(case, crossed), crossed, self.schedule([action]))
        self.assertIn("missing_direct_btc_eur_open", result["matched"]["reasons"])
        self.assertIsNone(result["matched"]["basket_minus_btc_eur"])
        attempts = result["policies"]["matched-btc-dca"]["orders"]
        self.assertTrue(attempts and all(row["status"] == "no_open" for row in attempts))

    def test_non_eur_sleeve_shortfalls_and_staking_sensitivity(self):
        market = self.market()
        day = START + DAY
        window = self.window(
            [receipt(START, 10), receipt(START, 1, "ETH"), receipt(day, 9, kind="withdrawal")],
            market,
        )
        action = revision(START, START, {"ETH": 5})
        staking = read_staking(
            {
                "schema": "qbt.rx.staking-sensitivity.v1",
                "credits": [{"at": stamp(day), "asset": "ETH", "rate": "0.10", "evidence": "synthetic terms"}],
            }
        )
        result = simulate(window, market, self.schedule([action]), funding_mode="common-in-kind", staking=staking)
        self.assertEqual(result["policies"]["cash"]["terminal_marked_eur"], "6")
        self.assertEqual(result["policies"]["cash"]["common_native_sleeve"], {"ETH": "1"})
        self.assertEqual(result["policies"]["current-dca"]["reasons"], ["unfunded_eur_withdrawal"])
        self.assertIsNone(result["policies"]["current-dca"]["terminal_marked_eur"])
        funded = self.window([receipt(START, 5), receipt(START, 1, "ETH")], market)
        result = simulate(funded, market, self.schedule([action]), funding_mode="common-in-kind", staking=staking)
        self.assertEqual(result["policies"]["current-dca"]["terminal_marked_eur"], "10")
        self.assertEqual(result["current_dca_staking_sensitivity"]["terminal_marked_eur"], "10.5")
        self.assertEqual(result["current_dca_staking_sensitivity"]["staking_credits"][0]["units"], "0.1")
        self.assertEqual(result["policies"]["current-dca"]["staking_credits"], [])

    def test_cli_writes_private_report_and_does_not_replace_existing_report(self):
        self.market()
        funding = self.root / "funding.json"
        funding.write_bytes(
            json_bytes({"earliest_event": stamp(START), "cutoff": stamp(CUTOFF), "flows": [receipt(START, 5)]})
        )
        schedule = self.root / "schedule.json"
        schedule.write_bytes(json_bytes({"schema": "qbt.rx.recurring-schedule.v1", "revisions": [], "history": []}))
        out = self.root / "report.json"
        command = [
            sys.executable,
            "-m",
            "apps.agents.lab_rx_policies",
            "--funding",
            str(funding),
            "--market",
            str(self.root / "market.json"),
            "--schedule",
            str(schedule),
            "--out",
            str(out),
        ]
        subprocess.run(command, check=True, capture_output=True)
        report = out.read_bytes()
        self.assertEqual(load_json(report.decode())["schema"], "qbt.rx.core-policies.v1")
        self.assertEqual(out.stat().st_mode & 0o777, 0o600)
        retry = subprocess.run(command, check=False, capture_output=True)
        self.assertEqual(retry.returncode, 2)
        self.assertEqual(out.read_bytes(), report)
