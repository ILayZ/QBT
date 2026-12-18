"""Alpaca paper execution and separate read-only historical market data adapters."""

import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, localcontext
from http.client import HTTPException
from queue import Empty, Queue
from socket import gaierror
from ssl import SSLError
from threading import BoundedSemaphore, Thread
from typing import Protocol
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from .venue_contract import (
    OrderIntent,
    VenueAccountMismatch,
    VenueOrder,
    VenueOrderReportUnusable,
    VenuePreflightFailed,
    VenueRejected,
    VenueSubmissionExpired,
    VenueUnavailable,
)

_PAPER = "https://paper-api.alpaca.markets"
_DATA = "https://data.alpaca.markets"
_MAX_RESPONSE = 1_048_576
_TIMEOUT = 8
_IN_FLIGHT = BoundedSemaphore(1)
_SYMBOL = re.compile(r"[A-Z][A-Z0-9.]{0,14}")
_SPOT = re.compile(r"[A-Z][A-Z0-9]{0,11}/USD")
_ORDER_ID = re.compile(r"[A-Za-z0-9_-]{1,48}")
_VENUE_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
_DECIMAL = re.compile(r"(?:0|[1-9][0-9]{0,17})(?:\.[0-9]{1,18})?")
_OPEN = frozenset({"accepted", "pending_new", "new", "accepted_for_bidding", "pending_cancel", "done_for_day"})
_STATUS = {"partially_filled": "partially_filled", "filled": "filled", "canceled": "canceled",
           "expired": "canceled", "rejected": "rejected"}
_TIMEFRAMES = {"1Min": timedelta(minutes=1), "5Min": timedelta(minutes=5), "1Hour": timedelta(hours=1)}


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Transport(Protocol):
    def __call__(self, method: str, url: str, headers: Mapping[str, str],
                 body: bytes | None) -> tuple[int, bytes]: ...


class _TransportFailure(VenueUnavailable):
    """Only fixed, credential-free messages may cross the worker boundary."""


def _safe_transport_error(error: Exception) -> _TransportFailure:
    cause = error.reason if isinstance(error, URLError) else error
    if isinstance(cause, TimeoutError):
        return _TransportFailure("Alpaca socket timed out")
    if isinstance(cause, gaierror):
        return _TransportFailure("Alpaca DNS resolution failed")
    if isinstance(cause, SSLError):
        return _TransportFailure("Alpaca TLS failed")
    if isinstance(error, URLError) or isinstance(cause, (OSError, HTTPException, ValueError)):
        return _TransportFailure("Alpaca connection or HTTP protocol failed")
    return _TransportFailure("Alpaca transport failed unexpectedly")


def _transport(method: str, url: str, headers: Mapping[str, str],
               body: bytes | None, *, before_send: Callable[[], None] | None = None) -> tuple[int, bytes]:
    """Bound caller wait across DNS, TLS and reads, with no overlapping retries."""
    if not _IN_FLIGHT.acquire(blocking=False):
        raise _TransportFailure("Previous Alpaca request has not finished")
    result: Queue[tuple[int, bytes] | _TransportFailure | VenueSubmissionExpired] = Queue(maxsize=1)

    def exchange():
        value: tuple[int, bytes] | _TransportFailure | VenueSubmissionExpired
        value = _TransportFailure("Alpaca transport failed unexpectedly")
        try:
            if before_send is None:
                value = _socket_transport(method, url, headers, body)
            else:
                value = _socket_transport(method, url, headers, body, before_send=before_send)
        except VenueSubmissionExpired:
            value = VenueSubmissionExpired("Paper order expired before Alpaca POST")
        except _TransportFailure as error:
            # Drop the worker traceback and any captured vendor exception chain.
            value = _TransportFailure(str(error))
        except Exception as error:
            value = _safe_transport_error(error)
        finally:
            _IN_FLIGHT.release()
            result.put_nowait(value)

    try:
        # Keep socket-level timeouts as well. If the total deadline expires,
        # the caller must treat any write as ambiguous, not as known unsent.
        Thread(target=exchange, name="qbt-alpaca", daemon=True).start()
    except RuntimeError:
        _IN_FLIGHT.release()
        raise _TransportFailure("Unable to start Alpaca transport") from None
    try:
        value = result.get(timeout=_TIMEOUT)
    except Empty:
        raise _TransportFailure("Alpaca request exceeded its deadline") from None
    if isinstance(value, (_TransportFailure, VenueSubmissionExpired)):
        raise value from None
    return value


def _socket_transport(method: str, url: str, headers: Mapping[str, str],
                      body: bytes | None, *, before_send: Callable[[], None] | None = None) -> tuple[int, bytes]:
    """Use TLS verification and never honor environmental proxies or redirects."""
    req = Request(url, data=body, headers=dict(headers), method=method)
    opener = build_opener(ProxyHandler({}), _NoRedirect())
    if before_send is not None:
        before_send()
    try:
        try:
            response = opener.open(req, timeout=_TIMEOUT)
        except HTTPError as exc:
            with exc:
                # The adapter never exposes error bodies, even when they echo credentials.
                return exc.code, b""
        with response:
            data = response.read(_MAX_RESPONSE + 1)
            if len(data) > _MAX_RESPONSE:
                raise _TransportFailure("Alpaca response exceeds size limit")
            return response.status, data
    except (URLError, OSError, HTTPException, ValueError, VenueSubmissionExpired) as error:
        # A transport/open error cannot retrospectively prove a POST was unsent.
        raise _safe_transport_error(error) from None


def _json_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def _bad_constant(value):
    raise ValueError("nonfinite JSON constant")


def _request(transport, origin, credentials, method, path, *, query=None, data=None, allowed=(200,),
             before_send: Callable[[], None] | None = None):
    # Origin and path roots are constants; all variable path segments are validated
    # and escaped by their caller.
    url = origin + path + ("?" + urlencode(query) if query else "")
    headers = {"Accept": "application/json"}
    if credentials is not None:
        headers.update({"APCA-API-KEY-ID": credentials[0], "APCA-API-SECRET-KEY": credentials[1]})
    body = None if data is None else json.dumps(data, separators=(",", ":")).encode("utf-8")
    if body is not None:
        headers["Content-Type"] = "application/json"
    # The default transport rechecks inside its worker immediately before opening
    # the request. An injected transport is checked before invoking it at all.
    if before_send is not None:
        before_send()
    try:
        if before_send is not None and transport is _transport:
            status, content = _transport(method, url, headers, body, before_send=before_send)
        else:
            try:
                status, content = transport(method, url, headers, body)
            except VenueSubmissionExpired:
                raise _TransportFailure("Alpaca custom transport returned no confirmed response") from None
    except _TransportFailure:
        raise
    except VenueUnavailable:
        raise _TransportFailure("Alpaca custom transport unavailable") from None
    except (OSError, HTTPException, ValueError) as error:
        raise _safe_transport_error(error) from None
    if status not in allowed:
        # Duplicate-ID and generic validation errors may follow an accepted order.
        # All non-acknowledged writes therefore remain ambiguous.
        raise VenueUnavailable(f"Alpaca returned HTTP {status}")
    if status in {204, 404}:
        return None
    try:
        if len(content) > _MAX_RESPONSE:
            raise ValueError("oversized")
        value = json.loads(content, parse_float=Decimal, parse_constant=_bad_constant, object_pairs_hook=_json_object)
        if not isinstance(value, dict):
            raise ValueError("not an object")
        return value
    except (ValueError, RecursionError, InvalidOperation):
        raise VenueUnavailable("Invalid Alpaca response") from None


def _credentials(key, secret):
    if not all(isinstance(part, str) and 1 <= len(part) <= 512 and part.isascii()
               and all(33 <= ord(c) <= 126 for c in part) for part in (key, secret)):
        raise ValueError("Both nonblank Alpaca credentials are required")
    return key, secret


def _symbol(value):
    if isinstance(value, str) and _SPOT.fullmatch(value):
        return "crypto"
    if isinstance(value, str) and _SYMBOL.fullmatch(value):
        return "us_equity"
    raise VenueRejected("Only US equity symbols and USD spot pairs are supported")


def _client_id(value):
    if not isinstance(value, str) or not _ORDER_ID.fullmatch(value):
        raise VenueRejected("Invalid Alpaca client order ID")


def _decimal(value, *, positive=False):
    if isinstance(value, bool) or not isinstance(value, (str, int, Decimal)):
        raise VenueUnavailable("Invalid Alpaca numeric field")
    if isinstance(value, Decimal) and (not value.is_finite() or not -18 <= value.adjusted() <= 17):
        raise VenueUnavailable("Invalid Alpaca numeric field")
    text = format(value, "f") if isinstance(value, Decimal) else str(value)
    if not _DECIMAL.fullmatch(text):
        raise VenueUnavailable("Invalid Alpaca numeric field")
    result = Decimal(text)
    if positive and result <= 0:
        raise VenueUnavailable("Invalid Alpaca positive numeric field")
    return result


def _utc(value):
    try:
        if isinstance(value, str):
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if not isinstance(value, datetime) or value.utcoffset() is None:
            raise ValueError
        return value.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        raise VenueUnavailable("Invalid Alpaca timestamp") from None


def _symbol_matches(actual, symbol):
    # Trading responses can use the legacy slashless representation of a pair.
    return actual == symbol or ("/" in symbol and actual == symbol.replace("/", ""))


@dataclass(frozen=True)
class InstrumentRules:
    symbol: str
    asset_class: str
    quantity_step: Decimal
    minimum_quantity: Decimal
    price_increment: Decimal | None
    time_in_force: str

    def tick_for(self, price: Decimal) -> Decimal:
        if self.price_increment is not None:
            return self.price_increment
        return Decimal("0.01") if price >= 1 else Decimal("0.0001")

    def validate_order(self, quantity: Decimal, price: Decimal) -> None:
        if not isinstance(quantity, Decimal) or not isinstance(price, Decimal):
            raise VenueRejected("Limit orders require Decimal size and price")
        try:
            q = _decimal(quantity, positive=True)
            p = _decimal(price, positive=True)
        except VenueUnavailable:
            raise VenueRejected("Limit orders require bounded positive size and price") from None
        with localcontext() as context:
            context.prec = 64
            if q < self.minimum_quantity or q % self.quantity_step or p % self.tick_for(p):
                raise VenueRejected("Order violates Alpaca minimum size, quantity step or price tick")


@dataclass(frozen=True)
class PaperCapabilities:
    account_id: str
    cash: Decimal
    rules: InstrumentRules


def _parse_order(raw, client_order_id, symbol, submitted=None):
    if raw.get("client_order_id") != client_order_id or not _symbol_matches(raw.get("symbol"), symbol):
        raise VenueUnavailable("Alpaca order identity mismatch")
    venue_id = raw.get("id")
    if not isinstance(venue_id, str) or not _VENUE_ID.fullmatch(venue_id):
        raise VenueUnavailable("Invalid Alpaca venue order ID")
    qty = _decimal(raw.get("qty"), positive=True)
    filled = _decimal(raw.get("filled_qty"))
    average = raw.get("filled_avg_price")
    average = _decimal(average, positive=True) if average is not None else None
    status = raw.get("status")
    if not isinstance(status, str):
        raise VenueUnavailable("Invalid Alpaca order status")
    if status in _OPEN:
        state = "partially_filled" if filled else "open"
    elif status in _STATUS:
        state = _STATUS[status]
    else:
        raise VenueUnavailable("Unmapped Alpaca order status")
    if (filled > qty or (filled == 0) != (average is None) or
            (state == "filled" and filled != qty) or
            (state == "partially_filled" and not 0 < filled < qty) or
            (state == "rejected" and filled != 0)):
        raise VenueUnavailable("Inconsistent Alpaca cumulative fill")
    if submitted is not None and (qty != submitted.quantity or raw.get("side") != submitted.side or
                                  _decimal(raw.get("limit_price"), positive=True) != submitted.limit_price):
        raise VenueUnavailable("Alpaca order acceptance did not match submitted terms")
    return VenueOrder(client_order_id, symbol, state, filled, average, venue_id)


class AlpacaPaper:
    """Paper-only execution. Never use an account shared with another writer."""

    def __init__(self, key_id: str, secret: str, *, transport: Transport = _transport,
                 now=None, expected_account_id: str | None = None):
        if expected_account_id is not None and not _VENUE_ID.fullmatch(expected_account_id):
            raise ValueError("Invalid expected Alpaca paper account ID")
        self.paper_account_id = expected_account_id
        self._credentials = _credentials(key_id, secret)
        self._transport = transport
        self._now = now if now is not None else lambda: datetime.now(timezone.utc)

    def _api(self, method, path, **kwargs):
        return _request(self._transport, _PAPER, self._credentials, method, path, **kwargs)

    def _account(self):
        account = self._api("GET", "/v2/account")
        ident = account.get("id")
        if not isinstance(ident, str) or not _VENUE_ID.fullmatch(ident):
            raise VenueUnavailable("Missing paper account identity")
        if self.paper_account_id is not None and ident != self.paper_account_id:
            raise VenueAccountMismatch("Paper account identity mismatch")
        return account

    @staticmethod
    def _submission_read(stage, read, *args):
        try:
            return read(*args)
        except VenueAccountMismatch:
            raise
        except VenueUnavailable:
            # This helper is called only from the read-only submission preflight.
            raise VenuePreflightFailed(stage) from None

    def _trade_account(self, asset_class):
        account = self._account()
        if (account.get("status") != "ACTIVE" or account.get("currency") != "USD" or
                account.get("account_blocked") is not False or account.get("trading_blocked") is not False or
                account.get("trade_suspended_by_user", False) is not False or
                (asset_class == "crypto" and account.get("crypto_status") != "ACTIVE")):
            raise VenueRejected("Paper account is not permitted to trade this asset")
        return account["id"], _decimal(account.get("cash"))

    def _instrument(self, symbol, asset_class):
        asset = self._api("GET", "/v2/assets/" + quote(symbol, safe=""))
        if (not _symbol_matches(asset.get("symbol"), symbol) or asset.get("class") != asset_class or
                asset.get("tradable") is not True or asset.get("status") != "active"):
            raise VenueRejected("Paper instrument is not active and tradable")
        if asset_class == "crypto":
            rules = InstrumentRules(symbol, asset_class, _decimal(asset.get("min_trade_increment"), positive=True),
                                    _decimal(asset.get("min_order_size"), positive=True),
                                    _decimal(asset.get("price_increment"), positive=True), "gtc")
        else:
            # Whole-share regular-session equity orders only in the common MVP.
            rules = InstrumentRules(symbol, asset_class, Decimal(1), Decimal(1), None, "day")
        return rules

    def probe(self, symbol: str) -> PaperCapabilities:
        asset_class = _symbol(symbol)
        ident, cash = self._trade_account(asset_class)
        return PaperCapabilities(ident, cash, self._instrument(symbol, asset_class))

    def equity_market_open(self) -> bool:
        clock = self._api("GET", "/v2/clock")
        timestamp = _utc(clock.get("timestamp"))
        next_close = _utc(clock.get("next_close"))
        now = _utc(self._now())
        if type(clock.get("is_open")) is not bool or abs(now - timestamp) > timedelta(seconds=30):
            raise VenueUnavailable("Invalid or stale Alpaca market clock")
        return clock["is_open"] and now < next_close

    def available_position(self, symbol: str) -> Decimal:
        _symbol(symbol)
        raw = self._api("GET", "/v2/positions/" + quote(symbol, safe=""), allowed=(200, 404))
        if raw is None:
            return Decimal(0)
        if not _symbol_matches(raw.get("symbol"), symbol) or raw.get("side") != "long":
            raise VenueUnavailable("Paper position does not match a long position in this symbol")
        quantity = _decimal(raw.get("qty"))
        available = _decimal(raw.get("qty_available"))
        if available > quantity:
            raise VenueUnavailable("Inconsistent Alpaca available position")
        return available

    def _submission_preflight(self, order: OrderIntent, asset_class: str) -> InstrumentRules:
        """Read and validate order prerequisites before entering the write path."""
        _, cash = self._submission_read("account", self._trade_account, asset_class)
        rules = self._submission_read("asset", self._instrument, order.symbol, asset_class)
        rules.validate_order(order.quantity, order.limit_price)
        if asset_class == "us_equity" and not self._submission_read("clock", self.equity_market_open):
            raise VenueRejected("US equity regular session is closed")
        with localcontext() as context:
            context.prec = 64
            if order.side == "buy" and order.quantity * order.limit_price > cash:
                raise VenueRejected("Paper cash, not margin buying power, limits purchases")
        if order.side == "sell" and order.quantity > self._submission_read(
                "position", self.available_position, order.symbol):
            raise VenueRejected("Paper sell exceeds available long position")
        return rules

    def submit(self, order: OrderIntent) -> VenueOrder:
        _client_id(order.client_order_id)
        if order.side not in ("buy", "sell"):
            raise VenueRejected("Only buy/sell limit orders are supported")
        rules = self._submission_preflight(order, _symbol(order.symbol))
        payload = {"symbol": order.symbol, "side": order.side, "type": "limit",
                   "qty": format(order.quantity, "f"), "limit_price": format(order.limit_price, "f"),
                   "time_in_force": rules.time_in_force, "client_order_id": order.client_order_id}

        def check_submission_deadline():
            if _utc(self._now()) > _utc(order.submission_deadline):
                raise VenueSubmissionExpired("Paper order expired before Alpaca POST")

        before_send = check_submission_deadline if order.submission_deadline is not None else None
        raw = self._api("POST", "/v2/orders", data=payload, allowed=(200, 201), before_send=before_send)
        return _parse_order(raw, order.client_order_id, order.symbol, order)

    def lookup(self, client_order_id: str, symbol: str) -> VenueOrder | None:
        _client_id(client_order_id)
        _symbol(symbol)
        if self.paper_account_id is not None:
            self._account()
        raw = self._api("GET", "/v2/orders:by_client_order_id",
                        query={"client_order_id": client_order_id}, allowed=(200, 404))
        if raw is None:
            return None
        try:
            return _parse_order(raw, client_order_id, symbol)
        except VenueUnavailable:
            # Positive evidence of the ID is useful to the resolved-order watch
            # even when the response is unfit for applying an order update.
            if self.paper_account_id is not None and raw.get("client_order_id") == client_order_id:
                raise VenueOrderReportUnusable("Unusable Alpaca report for the requested paper order") from None
            raise

    def cancel(self, client_order_id: str, symbol: str) -> VenueOrder:
        order = self.lookup(client_order_id, symbol)
        if order is None:
            raise VenueUnavailable("Paper order not yet visible; cancellation unconfirmed")
        if order.status in {"filled", "canceled", "rejected"}:
            return order
        self._api("DELETE", "/v2/orders/" + quote(order.venue_order_id, safe=""), allowed=(204,))
        # Alpaca can accept the cancel request even while a fill is in flight.
        updated = self.lookup(client_order_id, symbol)
        if (updated is None or updated.venue_order_id != order.venue_order_id or
                updated.filled_quantity < order.filled_quantity):
            raise VenueUnavailable("Paper cancellation not yet confirmed")
        return updated


@dataclass(frozen=True)
class ClosedBar:
    symbol: str
    start: datetime
    end: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal


@dataclass(frozen=True)
class BarPage:
    bars: tuple[ClosedBar, ...]
    next_page_token: str | None


@dataclass(frozen=True)
class QuoteSnapshot:
    timestamp: datetime
    bid: Decimal
    ask: Decimal


class AlpacaMarketData:
    """Read-only market data. Pass separate data credentials, or no credentials."""

    def __init__(self, *, key_id: str | None = None, secret: str | None = None,
                 transport: Transport = _transport):
        self._credentials = None if key_id is None and secret is None else _credentials(key_id, secret)
        self._transport = transport

    def latest_quote(self, symbol: str) -> QuoteSnapshot:
        asset_class = _symbol(symbol)
        params = {"symbols": symbol}
        if asset_class == "crypto":
            path = "/v1beta3/crypto/us/latest/quotes"
        else:
            path = "/v2/stocks/quotes/latest"
            params["feed"] = "iex"
        response = _request(self._transport, _DATA, self._credentials, "GET", path, query=params)
        quotes = response.get("quotes")
        row = quotes.get(symbol) if isinstance(quotes, dict) and set(quotes) == {symbol} else None
        if not isinstance(row, dict):
            raise VenueUnavailable("Expected a single Alpaca quote")
        bid = _decimal(row.get("bp"), positive=True)
        ask = _decimal(row.get("ap"), positive=True)
        if bid > ask:
            raise VenueUnavailable("Inconsistent Alpaca quote")
        return QuoteSnapshot(_utc(row.get("t")), bid, ask)

    def fetch_closed_bars(self, symbol: str, *, timeframe: str, start: datetime, end: datetime,
                          as_of: datetime, page_token: str | None = None) -> BarPage:
        asset_class = _symbol(symbol)
        if timeframe not in _TIMEFRAMES:
            raise VenueRejected("Unsupported Alpaca bar timeframe")
        start, end, as_of = _utc(start), _utc(end), _utc(as_of)
        if start >= end or end > as_of:
            raise VenueRejected("Market data requires start < end <= as_of")
        if page_token is not None and (not isinstance(page_token, str) or not 1 <= len(page_token) <= 512):
            raise VenueRejected("Invalid Alpaca page token")
        path = "/v1beta3/crypto/us/bars" if asset_class == "crypto" else "/v2/stocks/bars"
        query = {"symbols": symbol, "timeframe": timeframe, "start": start.isoformat(),
                 "end": end.isoformat(), "limit": 500, "sort": "asc"}
        if asset_class == "us_equity":
            query.update(feed="iex", adjustment="raw")
        if page_token is not None:
            query["page_token"] = page_token
        value = _request(self._transport, _DATA, self._credentials, "GET", path, query=query)
        by_symbol = value.get("bars")
        if not isinstance(by_symbol, dict) or set(by_symbol) - {symbol}:
            raise VenueUnavailable("Invalid Alpaca market data envelope")
        records = by_symbol.get(symbol, [])
        if not isinstance(records, list) or len(records) > 500:
            raise VenueUnavailable("Invalid Alpaca market data page")
        token = value.get("next_page_token")
        if token is not None and (not isinstance(token, str) or not 1 <= len(token) <= 512 or token == page_token):
            raise VenueUnavailable("Invalid Alpaca pagination token")
        result = []
        last = None
        duration = _TIMEFRAMES[timeframe]
        for record in records:
            if not isinstance(record, dict):
                raise VenueUnavailable("Invalid Alpaca bar")
            t = _utc(record.get("t"))
            if t < start or t > end or (last is not None and t <= last):
                raise VenueUnavailable("Invalid Alpaca bar ordering or coverage")
            last = t
            close_time = t + duration
            if close_time > end or close_time > as_of:
                continue
            o, h, low, c = (_decimal(record.get(k), positive=True) for k in ("o", "h", "l", "c"))
            volume = _decimal(record.get("v"))
            if h < max(o, c) or low > min(o, c) or low > h:
                raise VenueUnavailable("Invalid Alpaca OHLC prices")
            result.append(ClosedBar(symbol, t, close_time, o, h, low, c, volume))
        return BarPage(tuple(result), token)
