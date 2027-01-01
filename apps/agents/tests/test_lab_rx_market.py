import copy
import json
import tempfile
import unittest
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

from apps.agents.lab_rx_market import MarketData, coverage, price_evidence
from apps.agents.lab_rx_protocol import utc
from apps.agents.paper import InvalidInput, json_bytes

FIXTURES = Path(__file__).resolve().parents[1] / "examples/agent-lab"
MARKET = FIXTURES / "rx-market-synthetic.json"
INVENTORY = FIXTURES / "rx-market-inventory-synthetic.json"


def at(hour, minute=0):
    return utc(f"2026-02-01T{hour:02}:{minute:02}:00Z")


class TestMarket(unittest.TestCase):
    def setUp(self):
        self.market = MarketData.load(MARKET)

    def test_inverted_fx_and_crossed_timestamps(self):
        self.assertEqual(self.market.quote("USD", at(10)), (Decimal("0.8"), at(9, 30)))
        self.assertEqual(self.market.quote("SYN", at(10)), (Decimal(4), at(9, 30)))
        mark = self.market.mark("SYN", at(10))
        self.assertEqual([leg.observation.at for leg in mark.legs], [at(10), at(9, 30)])
        evidence = price_evidence(mark)
        self.assertTrue(evidence["legs"][1]["inverse"])
        self.assertEqual(evidence["legs"][1]["available_at"], "2026-02-01T09:30:00Z")
        fill = self.market.trade("SYN", at(10), Decimal(20))
        self.assertEqual(fill.status, "filled")
        self.assertGreater(fill.fx_cost_eur, Decimal(0))
        self.assertEqual(fill.fee_currency, "USD")
        short_age = MarketData.load(MARKET, max_age=timedelta(minutes=29))
        self.assertIsNone(short_age.mark("SYN", at(10)))
        self.assertIsNone(short_age.opening("SYN", at(10)))

    def test_no_future_marks_or_opens(self):
        self.assertIsNone(self.market.quote("BTC", at(10)))
        self.assertEqual(self.market.quote("BTC", at(10, 5)), (Decimal(12), at(10)))
        self.assertEqual(self.market.opening("BTC", at(10)).eur_mid, Decimal(11))
        self.assertIsNone(self.market.opening("BTC", at(10, 1)))
        self.assertIsNone(self.market.mark("BTC", at(12)))
        self.assertIsNone(self.market.mark("SYN", at(9, 59)))
        self.assertIsNone(self.market.mark("OLD", at(10)))
        with self.assertRaises(ValueError):
            self.market.quote("BTC", datetime(2026, 2, 1, 10))

    def test_unavailable_across_outage_and_proxy_never_executes(self):
        self.assertEqual(self.market.mark("STK", at(10)).coverage, "proxy")
        self.assertIsNone(self.market.mark("STK", at(10, 15)))
        self.assertIsNone(self.market.mark("STK", at(10, 50)))
        self.assertIsNone(self.market.opening("STK", at(11)))

    def test_dust_fee_in_base_and_no_double_spread(self):
        paid = Decimal(20)
        zero, base, stress = [self.market.trade("BTC", at(10), paid, scenario=k) for k in ("zero", "base", "stress")]
        self.assertEqual(base.schedule.version, "historical-v1")
        self.assertEqual(zero.gross_units, Decimal("1.801"))
        self.assertEqual(zero.eur / zero.gross_units, Decimal("11.1"))
        self.assertEqual(base.eur / base.gross_units, Decimal("11.1333"))
        self.assertEqual(base.fee, base.gross_units / 1000)
        self.assertEqual(base.net_units, base.gross_units - base.fee)
        self.assertEqual(base.fee_currency, "BTC")
        self.assertGreater(zero.net_units, base.net_units)
        self.assertGreater(base.net_units, stress.net_units)
        self.assertLessEqual(max(fill.eur for fill in (zero, base, stress)), paid)
        self.assertEqual(self.market.trade("BTC", at(10), Decimal("0.1")).status, "dust")
        sell = self.market.trade("BTC", at(10), Decimal(1), side="sell")
        self.assertEqual(sell.net_units, sell.gross_units + sell.fee)
        self.assertLessEqual(sell.net_units, 1)

    def test_coverage_retains_unsupported_positions_and_replays(self):
        inventory = json.loads(INVENTORY.read_bytes())
        report = coverage(self.market, inventory)
        self.assertEqual(report["coverage_counts"]["STK"], {"exact": 0, "proxy": 2, "missing": 2})
        self.assertTrue(report["matrix"]["NONE"][1]["material_unpriced"])
        self.assertEqual(report["eligible_full"], ["2026-02-01T11:00:00Z"])
        self.assertEqual(report["eligible_matched_btc"], ["2026-02-01T10:00:00Z", "2026-02-01T11:00:00Z"])
        self.assertEqual(json_bytes(report), json_bytes(coverage(MarketData.load(MARKET), inventory)))
        del inventory["times"][0]["positions"]["OLD"]
        with self.assertRaises(InvalidInput):
            coverage(self.market, inventory)

    def test_future_changes_do_not_affect_prior_prices_and_bad_files_reject(self):
        source = json.loads(MARKET.read_bytes())
        source["series"][1]["rows"][2]["mid"] = "900"
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / "fixture.json"
            path.write_bytes(json_bytes(source))
            revised = MarketData.load(path)
            self.assertEqual(revised.quote("BTC", at(10, 5)), self.market.quote("BTC", at(10, 5)))
            with self.assertRaises(InvalidInput):
                MarketData.load(path, expected_sha256=self.market.fingerprint)
            source["series"][1]["rows"][2]["available"] = "2026-02-01T10:59:59Z"
            path.write_bytes(json_bytes(source))
            with self.assertRaises(InvalidInput):
                MarketData.load(path)

    def test_equal_freshness_uses_stable_source_identity(self):
        source = json.loads(MARKET.read_bytes())
        alternate = copy.deepcopy(source["series"][1])
        alternate["source"] = "zzz-synthetic-alternate"
        alternate["rows"][1]["mid"] = "13"
        source["series"].append(alternate)
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / "fixture.json"
            for later_mid in ("14", "15", "16", "17"):
                alternate["rows"][2]["mid"] = later_mid
                path.write_bytes(json_bytes(source))
                market = MarketData.load(path)
                self.assertEqual(market.quote("BTC", at(10, 5)), (Decimal(13), at(10)))

    def test_expired_history_uses_assumption_and_reject_is_explicit(self):
        source = json.loads(MARKET.read_bytes())
        source["schedules"][0]["expires"] = "2026-02-01T10:00:00Z"
        source["schedules"][1]["reject"] = True
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / "fixture.json"
            path.write_bytes(json_bytes(source))
            fill = MarketData.load(path).trade("BTC", at(10), Decimal(20))
            self.assertEqual(fill.status, "venue_reject")
            self.assertEqual(fill.schedule.basis, "assumed")


if __name__ == "__main__":
    unittest.main()
