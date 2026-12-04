"""Contract tests exercise the offline EEA Demo SPOT wire format, never the network."""

import unittest
from decimal import Decimal

from apps.agents.okx_demo import FixtureTransport, OKXDemoFixtureVenue
from apps.agents.venue_contract import OrderIntent, VenueRejected, VenueUnavailable

SYMBOL = "BTC-EUR"
CLIENT = "QBTA031"

INSTRUMENT = {
    "code": "0",
    "data": [{
        "instId": SYMBOL, "instType": "SPOT", "baseCcy": "BTC", "quoteCcy": "EUR",
        "state": "live", "tickSz": "0.1", "lotSz": "0.00001", "minSz": "0.0001",
    }],
}


def ack(code="0", *, client=CLIENT, venue="123"):
    return {"code": "0" if code == "0" else "1",
            "data": [{"clOrdId": client, "ordId": venue, "sCode": code}]}


def status(state="live", fill="0", avg="", **changes):
    return {"code": "0", "data": [{
        "instId": SYMBOL, "instType": "SPOT", "clOrdId": CLIENT, "ordId": "123",
        "state": state, "tdMode": "cash", "ordType": "limit", "sz": "0.001",
        "accFillSz": fill, "avgPx": avg, "side": "buy", "px": "24500.2", **changes,
    }]}


def adapter(*responses, instrument=INSTRUMENT):
    transport = FixtureTransport(list(responses))
    return OKXDemoFixtureVenue(transport, SYMBOL, instrument), transport


class OKXDemoContractTests(unittest.TestCase):
    def intent(self, *, client=CLIENT, symbol=SYMBOL, size="0.001", price="24500.2000"):
        return OrderIntent(client, symbol, "buy", Decimal(size), Decimal(price))

    def test_submit_follows_demo_flag_cash_limit_and_exact_client_id(self):
        venue, transport = adapter(ack(), status())
        response = venue.submit(self.intent())
        self.assertEqual(response.status, "open")
        self.assertEqual(response.client_order_id, CLIENT)
        create, lookup = transport.requests
        self.assertEqual(create.method, "POST")
        self.assertEqual(create.path, "/api/v5/trade/order")
        self.assertEqual(create.body, {
            "instId": SYMBOL, "clOrdId": CLIENT, "tdMode": "cash", "ordType": "limit",
            "side": "buy", "sz": "0.001", "px": "24500.2",
        })
        self.assertEqual(lookup.method, "GET")
        self.assertEqual(lookup.path, f"/api/v5/trade/order?instId={SYMBOL}&clOrdId={CLIENT}")
        self.assertIsNone(lookup.body)
        self.assertEqual([r.headers for r in transport.requests], [{"x-simulated-trading": "1"}] * 2)

    def test_validation_rejects_before_request(self):
        bad = [
            self.intent(client="paper-0"), self.intent(client="A" * 33),
            self.intent(client="русский"), self.intent(symbol="BTC-EUR-SWAP"),
            self.intent(size="0.00001"), self.intent(size="0.001002"),
            self.intent(price="24500.21"), self.intent(price="NaN"), self.intent(price="0"),
        ]
        for order in bad:
            with self.subTest(order=order):
                venue, transport = adapter()
                with self.assertRaises(VenueRejected):
                    venue.submit(order)
                self.assertEqual(transport.requests, [])

    def test_cancel_ack_is_not_terminal_and_fills_remain_cumulative(self):
        venue, transport = adapter(ack(), status("partially_filled", "0.00050", "24500.1"),
                                   status("canceled", "0.00050", "24500.1"))
        first = venue.cancel(CLIENT, SYMBOL)
        self.assertEqual(first.status, "partially_filled")
        self.assertEqual(first.filled_quantity, Decimal("0.0005"))
        self.assertEqual(first.average_fill_price, Decimal("24500.1"))
        self.assertEqual(venue.lookup(CLIENT, SYMBOL).status, "canceled")
        self.assertEqual(transport.requests[0].path, "/api/v5/trade/cancel-order")
        self.assertTrue(all(r.headers == {"x-simulated-trading": "1"} for r in transport.requests))

    def test_malformed_unknown_and_ambiguous_never_claim_success(self):
        for response in (
            None, {"code": "0", "data": []}, status("unknown"),
            status("filled", "0.01", "24500"), status("filled", "0.001"),
            status(tdMode="cross"), status(clOrdId="other"),
        ):
            with self.subTest(response=response):
                venue, _ = adapter(response)
                with self.assertRaises(VenueUnavailable):
                    venue.lookup(CLIENT, SYMBOL)
        absent = {"code": "51603", "data": []}
        venue, _ = adapter(absent)
        self.assertIsNone(venue.lookup(CLIENT, SYMBOL))
        for lookup in (absent, status(ordId="999"), status(px="24000"), status(side="sell")):
            venue, transport = adapter(ack(), lookup)
            with self.assertRaises(VenueUnavailable):
                venue.submit(self.intent())
            self.assertEqual(sum(r.method == "POST" for r in transport.requests), 1)
        for ambiguous in (ack("51016"), ack(client="different"), ack(venue=""), None):
            venue, transport = adapter(ambiguous)
            with self.assertRaises(VenueUnavailable):
                venue.submit(self.intent())
            self.assertEqual(len(transport.requests), 1)
        venue, _ = adapter(ack("51007"))
        with self.assertRaises(VenueRejected):
            venue.submit(self.intent())

    def test_capability_probe_is_fixture_only_and_validates_spot_metadata(self):
        for changes in ({"instType": "SWAP"}, {"state": "suspend"}, {"tickSz": "0"}, {"quoteCcy": "USDT"}):
            with self.subTest(changes=changes):
                wrong = {"code": "0", "data": [{**INSTRUMENT["data"][0], **changes}]}
                with self.assertRaises(VenueUnavailable):
                    adapter(instrument=wrong)
        with self.assertRaises(TypeError):
            OKXDemoFixtureVenue(object(), SYMBOL, INSTRUMENT)


if __name__ == "__main__":
    unittest.main()
