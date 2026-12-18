"""Contract coverage for paper-only Alpaca integration; no network or keys."""

import json
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from threading import BoundedSemaphore, Event
from unittest.mock import MagicMock, Mock, patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

from apps.agents.alpaca import AlpacaMarketData, AlpacaPaper, _transport
from apps.agents.venue_contract import (
    OrderIntent,
    VenueAccountMismatch,
    VenueOrderReportUnusable,
    VenuePreflightFailed,
    VenueRejected,
    VenueSubmissionExpired,
    VenueUnavailable,
)

D = Decimal
NOW = datetime(2026, 12, 4, 15, 0, tzinfo=timezone.utc)
MARKET = {"is_open": True, "timestamp": NOW.isoformat(), "next_close": "2026-12-04T21:00:00Z"}
ACCOUNT = {"id": "test-account", "currency": "USD", "status": "ACTIVE", "crypto_status": "ACTIVE",
           "account_blocked": False, "trading_blocked": False, "cash": "1000", "buying_power": "100000"}
EQUITY = {"symbol": "AAPL", "class": "us_equity", "status": "active", "tradable": True}
CRYPTO = {"symbol": "BTC/USD", "class": "crypto", "status": "active", "tradable": True,
          "min_order_size": "0.001", "min_trade_increment": "0.0001", "price_increment": "0.01"}


def raw_order(**fields):
    return {"id": "alpaca-1", "client_order_id": "paper-1", "symbol": "AAPL", "side": "buy", "qty": "2",
            "limit_price": "125", "filled_qty": "0", "filled_avg_price": None, "status": "accepted", **fields}


class TransportDeadlineTests(unittest.TestCase):
    def test_transport_preserves_safe_diagnostics_without_raw_exception_details(self):
        from socket import gaierror
        from ssl import SSLError
        from urllib.error import URLError

        for error, safe in (
            (URLError(gaierror("secret host")), "DNS resolution failed"),
            (URLError(SSLError("secret TLS detail")), "TLS failed"),
            (TimeoutError("secret request"), "socket timed out"),
            (VenueUnavailable("secret reason"), "failed unexpectedly"),
        ):
            with (
                self.subTest(error=type(error).__name__),
                patch("apps.agents.alpaca.build_opener") as opener,
                self.assertRaisesRegex(VenueUnavailable, safe) as caught,
            ):
                opener.return_value.open.side_effect = error
                AlpacaMarketData().latest_quote("AAPL")
            self.assertNotIn("secret", str(caught.exception))
            self.assertIsNone(caught.exception.__cause__)
            self.assertIsNone(caught.exception.__context__)

    def test_custom_transport_uses_fixed_categories(self):
        from socket import gaierror

        for error, diagnostic in (
            (gaierror("sensitive host"), "DNS resolution failed"),
            (VenueUnavailable("sensitive trace"), "custom transport unavailable"),
        ):
            with self.subTest(error=type(error).__name__):
                source = AlpacaMarketData(transport=lambda *_: None)
                with self.assertRaisesRegex(VenueUnavailable, diagnostic) as caught:
                    with patch.object(source, "_transport", side_effect=error):
                        source.latest_quote("AAPL")
                self.assertNotIn("sensitive", str(caught.exception))

    def test_response_size_diagnostic_crosses_transport_boundary(self):
        from io import BytesIO

        with (
            patch("apps.agents.alpaca._MAX_RESPONSE", 4),
            patch("apps.agents.alpaca.build_opener") as opener,
            self.assertRaisesRegex(VenueUnavailable, "response exceeds size limit"),
        ):
            response = BytesIO(b"12345")
            response.status = 200
            opener.return_value.open.return_value = response
            AlpacaMarketData().latest_quote("AAPL")

    def test_total_deadline_returns_ambiguous_without_overlapping_request(self):
        started, release = Event(), Event()
        slot = BoundedSemaphore(1)

        def stalled(*_args):
            started.set()
            release.wait(5)
            return 200, b"{}"

        with (
            patch("apps.agents.alpaca._socket_transport", side_effect=stalled) as socket_transport,
            patch("apps.agents.alpaca._IN_FLIGHT", slot),
            patch("apps.agents.alpaca._TIMEOUT", 0.1),
        ):
            try:
                with self.assertRaisesRegex(VenueUnavailable, "deadline"):
                    _transport("POST", "https://paper-api.alpaca.markets/v2/orders", {}, b"{}")
                self.assertTrue(started.is_set())
                with self.assertRaisesRegex(VenueUnavailable, "Previous"):
                    _transport("POST", "https://paper-api.alpaca.markets/v2/orders", {}, b"{}")
                self.assertEqual(socket_transport.call_count, 1)
            finally:
                release.set()
                if slot.acquire(timeout=2):
                    slot.release()


class Fake:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, method, url, headers, body):
        self.calls.append((method, url, dict(headers), None if body is None else json.loads(body)))
        if not self.responses:
            raise AssertionError(f"Unexpected request: {method} {url}")
        status, content = self.responses.pop(0)
        if isinstance(content, BaseException):
            raise content
        return status, content if isinstance(content, bytes) else json.dumps(content).encode()


class AlpacaPaperTests(unittest.TestCase):
    def make(self, *responses):
        self.remote = Fake(*responses)
        self.client = AlpacaPaper("paper-key", "paper-secret", transport=self.remote, now=lambda: NOW)
        return self.client

    def intent(self, *, symbol="AAPL", side="buy", quantity="2", price="125"):
        return OrderIntent("paper-1", symbol, side, D(quantity), D(price))

    def test_equity_preflight_next_open_is_not_assumed_and_order_is_limit_day(self):
        client = self.make((200, ACCOUNT), (200, EQUITY), (200, MARKET), (201, raw_order()))
        result = client.submit(self.intent())
        self.assertEqual((result.status, result.venue_order_id), ("open", "alpaca-1"))
        self.assertEqual([urlsplit(call[1]).path for call in self.remote.calls],
                         ["/v2/account", "/v2/assets/AAPL", "/v2/clock", "/v2/orders"])
        self.assertTrue(all(call[1].startswith("https://paper-api.alpaca.markets/") for call in self.remote.calls))
        self.assertEqual(self.remote.calls[-1][3],
                         {"symbol": "AAPL", "side": "buy", "type": "limit", "qty": "2", "limit_price": "125",
                          "time_in_force": "day", "client_order_id": "paper-1"})
        self.assertFalse(self.remote.responses)

    def test_each_submit_read_failure_is_classified_before_post(self):
        preflights = [
            ("account", ACCOUNT), ("asset", EQUITY), ("clock", MARKET),
            ("position", {"symbol": "AAPL", "side": "long", "qty": "2", "qty_available": "2"}),
        ]
        for n, (stage, _) in enumerate(preflights):
            for response in ((503, {}), (200, TimeoutError("paper-secret")), (200, b"not-json")):
                with self.subTest(stage=stage, response=response):
                    client = self.make(*((200, body) for _, body in preflights[:n]), response)
                    with self.assertRaises(VenuePreflightFailed) as caught:
                        client.submit(self.intent(side="sell"))
                    self.assertEqual(caught.exception.stage, stage)
                    self.assertNotIn("paper-secret", str(caught.exception))
                    self.assertEqual([call[0] for call in self.remote.calls], ["GET"] * (n + 1))

    def test_only_a_valid_mismatched_pin_is_a_hard_account_error(self):
        for identity in ("other-account", "", None):
            with self.subTest(identity=identity):
                client = self.make((200, dict(ACCOUNT, id=identity)))
                client.paper_account_id = "test-account"
                if identity == "other-account":
                    with self.assertRaises(VenueAccountMismatch) as caught:
                        client.submit(self.intent())
                    self.assertNotIn(identity, str(caught.exception))
                else:
                    with self.assertRaises(VenuePreflightFailed) as caught:
                        client.submit(self.intent())
                    self.assertEqual(caught.exception.stage, "account")
                self.assertEqual([(c[0], urlsplit(c[1]).path) for c in self.remote.calls],
                                 [("GET", "/v2/account")])

    def test_deadline_crossed_in_each_preflight_blocks_post(self):
        preflights = [("/v2/account", ACCOUNT), ("/v2/assets/AAPL", EQUITY), ("/v2/clock", MARKET),
                      ("/v2/positions/AAPL", {"symbol": "AAPL", "side": "long", "qty": "2", "qty_available": "2"})]
        for elapsed_path, _ in preflights:
            with self.subTest(path=elapsed_path):
                self.assert_preflight_expiry(preflights, elapsed_path)

    def assert_preflight_expiry(self, preflights, elapsed_path):
        now = NOW
        remote = Fake(*((200, body) for _, body in preflights))

        def transport(method, url, headers, body):
            nonlocal now
            result = remote(method, url, headers, body)
            if urlsplit(url).path == elapsed_path:
                now += timedelta(seconds=2)
            return result

        venue = AlpacaPaper("paper-key", "paper-secret", transport=transport, now=lambda: now)
        order = replace(self.intent(side="sell"), submission_deadline=NOW + timedelta(seconds=1))
        with self.assertRaises(VenueSubmissionExpired):
            venue.submit(order)
        self.assertEqual([(c[0], urlsplit(c[1]).path) for c in remote.calls],
                         [("GET", path) for path, _ in preflights])

    def test_default_transport_rechecks_after_request_setup(self):
        now = NOW
        remote = Fake((200, ACCOUNT), (200, EQUITY), (200, MARKET))
        setup_count = 0

        def build_opener(*_handlers):
            nonlocal setup_count, now
            setup_count += 1
            if setup_count == 4:
                # The adapter's caller-thread check already passed, but the
                # network worker has not called opener.open yet.
                now += timedelta(seconds=2)

            def open_request(request, *, timeout):
                status, content = remote(request.get_method(), request.full_url, {}, request.data)
                response = MagicMock()
                response.status = status
                response.read.return_value = content
                response.__enter__.return_value = response
                return response

            return Mock(open=open_request)

        client = AlpacaPaper("paper-key", "paper-secret", now=lambda: now)
        with patch("apps.agents.alpaca.build_opener", build_opener):
            with self.assertRaises(VenueSubmissionExpired):
                client.submit(replace(self.intent(), submission_deadline=NOW + timedelta(seconds=1)))
        self.assertEqual(setup_count, 4)
        self.assertEqual([x[0] for x in remote.calls], ["GET", "GET", "GET"])

    def test_closed_market_blocked_account_and_sell_without_position_do_not_submit(self):
        cases = [
            ([(200, {**ACCOUNT, "trading_blocked": True})], self.intent()),
            ([(200, {**ACCOUNT, "crypto_status": "LIMITED"})], self.intent(symbol="BTC/USD")),
            ([(200, ACCOUNT), (200, EQUITY), (200, {**MARKET, "is_open": False})], self.intent()),
            ([(200, ACCOUNT), (200, EQUITY), (200, MARKET), (404, {})], self.intent(side="sell")),
            ([(200, ACCOUNT), (200, EQUITY), (200, MARKET)], self.intent(quantity="10")),
            ([(200, ACCOUNT), (200, EQUITY)], self.intent(price="125.001")),
            ([(200, ACCOUNT), (200, EQUITY)], self.intent(quantity="0.5")),
        ]
        for responses, intent in cases:
            with self.subTest(responses=responses):
                client = self.make(*responses)
                with self.assertRaises(VenueRejected):
                    client.submit(intent)
                self.assertTrue(all(x[0] == "GET" for x in self.remote.calls))
                self.assertFalse(self.remote.responses)

    def test_stale_session_clock_fails_closed(self):
        stale = {**MARKET, "timestamp": "2026-12-04T14:59:29Z"}
        client = self.make((200, ACCOUNT), (200, EQUITY), (200, stale))
        with self.assertRaises(VenueUnavailable):
            client.submit(self.intent())
        self.assertTrue(all(call[0] == "GET" for call in self.remote.calls))

    def test_crypto_limit_gtc_enforces_lot_minimum_and_tick(self):
        for quantity, price in (("0.0009", "60000"), ("0.00101", "60000"), ("0.001", "60000.001")):
            with self.subTest(quantity=quantity, price=price):
                client = self.make((200, ACCOUNT), (200, CRYPTO))
                with self.assertRaises(VenueRejected):
                    client.submit(self.intent(symbol="BTC/USD", quantity=quantity, price=price))
                self.assertEqual(len(self.remote.calls), 2)
        accepted = raw_order(symbol="BTCUSD", qty="0.001", limit_price="60000")
        client = self.make((200, ACCOUNT), (200, CRYPTO), (200, accepted))
        order = client.submit(self.intent(symbol="BTC/USD", quantity="0.001", price="60000"))
        self.assertEqual(order.symbol, "BTC/USD")
        self.assertTrue(self.remote.calls[1][1].endswith("/v2/assets/BTC%2FUSD"))
        self.assertEqual(self.remote.calls[-1][3]["time_in_force"], "gtc")
        self.assertTrue(all("/clock" not in call[1] for call in self.remote.calls))

    def test_partial_fill_survives_cancel_and_lookup_uses_the_same_client_id(self):
        partial = raw_order(filled_qty="0.5", filled_avg_price="124.99", status="partially_filled")
        canceled = {**partial, "status": "canceled"}
        client = self.make((200, partial), (204, b""), (200, canceled))
        order = client.cancel("paper-1", "AAPL")
        self.assertEqual((order.status, order.filled_quantity, order.average_fill_price),
                         ("canceled", D("0.5"), D("124.99")))
        self.assertEqual([x[0] for x in self.remote.calls], ["GET", "DELETE", "GET"])
        self.assertEqual(self.remote.calls[1][1], "https://paper-api.alpaca.markets/v2/orders/alpaca-1")
        self.assertEqual(parse_qs(urlsplit(self.remote.calls[2][1]).query), {"client_order_id": ["paper-1"]})

    def test_only_matching_positive_lookup_on_pinned_account_identifies_an_unusable_report(self):
        for response, pinned, expected in (
            ((200, {"client_order_id": "paper-1", "symbol": "MSFT"}), True, VenueOrderReportUnusable),
            ((200, {"client_order_id": "paper-2", "symbol": "MSFT"}), True, VenueUnavailable),
            ((200, {"client_order_id": "paper-1", "symbol": "MSFT"}), False, VenueUnavailable),
            ((503, {"client_order_id": "paper-1"}), True, VenueUnavailable),
            ((200, TimeoutError()), True, VenueUnavailable),
            ((404, {"client_order_id": "paper-1"}), True, None),
        ):
            with self.subTest(pinned=pinned, expected=expected):
                remote = Fake(*([(200, ACCOUNT)] if pinned else []), response)
                client = AlpacaPaper(
                    "paper-key", "paper-secret", transport=remote,
                    expected_account_id=ACCOUNT["id"] if pinned else None,
                )
                if expected is None:
                    self.assertIsNone(client.lookup("paper-1", "AAPL"))
                else:
                    with self.assertRaises(VenueUnavailable) as failure:
                        client.lookup("paper-1", "AAPL")
                    if expected is VenueOrderReportUnusable:
                        self.assertIs(type(failure.exception), expected)
                    else:
                        self.assertNotIsInstance(failure.exception, VenueOrderReportUnusable)

    def test_lookup_missing_and_cancel_pending_are_not_acknowledged_as_canceled(self):
        client = self.make((404, {}), (200, raw_order()), (204, b""), (200, raw_order(status="pending_cancel")))
        self.assertIsNone(client.lookup("paper-1", "AAPL"))
        self.assertEqual(client.cancel("paper-1", "AAPL").status, "open")

    def test_ambiguous_post_is_not_retried_and_never_echoes_credentials(self):
        for failure in [(422, {"message": "paper-secret duplicate"}), (302, {}), (200, TimeoutError("paper-secret")),
                        (201, raw_order(limit_price="115")), (201, b"not-json"),
                        (200, VenueSubmissionExpired("not proof after transport invocation")),
                        (200, VenuePreflightFailed("account")), (200, VenueAccountMismatch("fixture"))]:
            with self.subTest(failure=failure):
                client = self.make((200, ACCOUNT), (200, EQUITY), (200, MARKET), failure)
                with self.assertRaises(VenueUnavailable) as caught:
                    client.submit(self.intent())
                self.assertNotIsInstance(caught.exception, (VenuePreflightFailed, VenueAccountMismatch))
                self.assertNotIn("paper-secret", str(caught.exception))
                self.assertEqual(sum(call[0] == "POST" for call in self.remote.calls), 1)

    def test_unreconciled_fill_and_unknown_status_fail_closed(self):
        for response in (raw_order(status="filled", filled_qty="1", filled_avg_price="123"),
                         raw_order(status="replaced"), raw_order(client_order_id="other"),
                         raw_order(status="partially_filled", filled_qty="1")):
            with self.subTest(response=response):
                client = self.make((200, response))
                with self.assertRaises(VenueUnavailable):
                    client.lookup("paper-1", "AAPL")


class MarketDataTests(unittest.TestCase):
    def test_equity_and_crypto_read_only_hosts_and_only_closed_bars(self):
        start = datetime(2026, 12, 4, 14, tzinfo=timezone.utc)
        end = datetime(2026, 12, 4, 14, 6, tzinfo=timezone.utc)
        template = {"t": "2026-12-04T14:00:00Z", "o": 100.00, "h": 101.00, "l": 98.00, "c": 99.00, "v": 20}
        unfinished = {**template, "t": "2026-12-04T14:05:00Z"}
        for sym, path in (("AAPL", "/v2/stocks/bars"), ("BTC/USD", "/v1beta3/crypto/us/bars")):
            with self.subTest(sym=sym):
                remote = Fake((200, {"bars": {sym: [template, unfinished]}, "next_page_token": "page2"}))
                data = AlpacaMarketData(transport=remote)
                page = data.fetch_closed_bars(sym, timeframe="5Min", start=start, end=end, as_of=end)
                self.assertEqual((len(page.bars), page.bars[0].close, page.next_page_token), (1, D("99"), "page2"))
                self.assertEqual(page.bars[0].end.minute, 5)
                method, url, headers, body = remote.calls[0]
                parsed = urlsplit(url)
                self.assertEqual((method, parsed.scheme, parsed.hostname, parsed.path, body),
                                 ("GET", "https", "data.alpaca.markets", path, None))
                self.assertNotIn("APCA-API-KEY-ID", headers)
                self.assertEqual(parse_qs(parsed.query).get("feed"), ["iex"] if sym == "AAPL" else None)

    def test_default_transport_disables_redirects_and_environment_proxy(self):
        seen = []

        class FakeOpener:
            def open(self, request, *, timeout):
                self.timeout = timeout
                raise HTTPError(request.full_url, 302, "redirect", {}, None)

        def opener(*handlers):
            seen.extend(handlers)
            return FakeOpener()

        with patch("apps.agents.alpaca.build_opener", opener):
            status, body = _transport("GET", "https://paper-api.alpaca.markets/v2/account", {}, None)
        self.assertEqual((status, body), (302, b""))
        self.assertEqual(seen[0].proxies, {})
        self.assertIsNone(seen[1].redirect_request(None, None, 302, None, {}, "https://example.invalid"))


if __name__ == "__main__":
    unittest.main()
