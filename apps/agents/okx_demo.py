"""Offline-only portability exercise for the OKX EEA SPOT Demo wire format."""

import re
from collections import deque
from copy import deepcopy
from dataclasses import dataclass
from decimal import Decimal
from typing import cast
from urllib.parse import urlencode

from .venue_contract import OrderIntent, OrderStatus, VenueOrder, VenueRejected, VenueUnavailable

_CLIENT_ID = re.compile(r"[A-Za-z0-9]{1,32}")
_SYMBOL = re.compile(r"[A-Z0-9]{1,14}-[A-Z0-9]{1,14}")
_NUMBER = re.compile(r"(?:0|[1-9][0-9]{0,17})(?:\.[0-9]{1,18})?")
_VENUE_ID = re.compile(r"[0-9]{1,32}")
_STATES = {
    "live": "open",
    "partially_filled": "partially_filled",
    "filled": "filled",
    "canceled": "canceled",
    "mmp_canceled": "canceled",
}
# Specific confirmed order-validation errors only. Unknown/retry/duplicate codes
# are ambiguous and cannot permit the runtime to treat submission as absent.
_ORDER_REJECTS = frozenset({"51000", "51006", "51007", "51121"})


@dataclass(frozen=True)
class FixtureRequest:
    method: str
    path: str
    headers: dict[str, str]
    body: dict[str, str] | None


class FixtureTransport:
    """Only records requests and returns preloaded replies. No I/O or callbacks."""

    def __init__(self, replies: list[dict[str, object] | None]):
        self._replies = deque(deepcopy(replies))
        self.requests: list[FixtureRequest] = []

    def next(self, request: FixtureRequest) -> dict[str, object]:
        self.requests.append(request)
        if not self._replies or not isinstance((reply := self._replies.popleft()), dict):
            raise VenueUnavailable("OKX Demo fixture reply unavailable")
        return reply


def _decimal(value: object, *, positive: bool = True) -> Decimal:
    if not isinstance(value, str) or not _NUMBER.fullmatch(value):
        raise ValueError("invalid bounded decimal")
    number = Decimal(value)
    if positive and number == 0:
        raise ValueError("nonpositive decimal")
    return number


def _format(value: Decimal) -> str:
    if not isinstance(value, Decimal) or not value.is_finite() or not -18 <= value.adjusted() <= 17:
        raise ValueError("invalid bounded decimal")
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    _decimal(text)
    return text


def _divisible(value: Decimal, step: Decimal) -> bool:
    # Rational integer arithmetic is immune to ambient Decimal precision.
    n, d = value.as_integer_ratio()
    sn, sd = step.as_integer_ratio()
    return (n * sd) % (d * sn) == 0


@dataclass(frozen=True)
class SpotRules:
    symbol: str
    tick: Decimal
    lot: Decimal
    minimum_quantity: Decimal

    @classmethod
    def from_fixture(cls, symbol: str, response: dict[str, object]) -> "SpotRules":
        if not _SYMBOL.fullmatch(symbol):
            raise VenueRejected("unsupported OKX SPOT symbol")
        base, quote = symbol.split("-")
        item = _item(response)
        if (
            item.get("instType") != "SPOT"
            or item.get("instId") != symbol
            or item.get("baseCcy") != base
            or item.get("quoteCcy") != quote
            or item.get("state") != "live"  # instrument metadata, not client mode
        ):
            raise VenueUnavailable("OKX Demo SPOT capabilities are unavailable")
        try:
            tick, lot, minimum = (_decimal(item.get(k)) for k in ("tickSz", "lotSz", "minSz"))
            if not _divisible(minimum, lot):
                raise ValueError("minimum not aligned")
        except ValueError:
            raise VenueUnavailable("invalid OKX Demo price or quantity constraints") from None
        return cls(symbol, tick, lot, minimum)


def _item(response: dict[str, object]) -> dict[str, object]:
    if not isinstance(response, dict) or response.get("code") != "0":
        raise VenueUnavailable("unconfirmed OKX Demo response")
    data = response.get("data")
    if not isinstance(data, list) or len(data) != 1 or not isinstance(data[0], dict):
        raise VenueUnavailable("ambiguous OKX Demo fixture response")
    return data[0]


class OKXDemoFixtureVenue:
    """PaperVenue-compatible fixture only. Do not bind to a production runtime."""

    def __init__(self, transport: FixtureTransport, symbol: str, instrument_response: dict[str, object]):
        if type(transport) is not FixtureTransport:
            raise TypeError("only the offline fixture transport is supported")
        self._transport = transport
        self.rules = SpotRules.from_fixture(symbol, instrument_response)

    def _identity(self, client_order_id: str, symbol: str) -> dict[str, str]:
        if not isinstance(client_order_id, str) or not _CLIENT_ID.fullmatch(client_order_id):
            raise VenueRejected("OKX client ID must have 1–32 ASCII alphanumeric characters")
        if symbol != self.rules.symbol:
            raise VenueRejected("unsupported OKX Demo instrument")
        return {"instId": symbol, "clOrdId": client_order_id}

    def _request(
        self, method: str, path: str, body: dict[str, str] | None = None
    ) -> dict[str, object]:
        return self._transport.next(FixtureRequest(method, path, {"x-simulated-trading": "1"}, body))

    def submit(self, order: OrderIntent) -> VenueOrder:
        identity = self._identity(order.client_order_id, order.symbol)
        if order.side not in ("buy", "sell"):
            raise VenueRejected("unsupported OKX Demo order side")
        try:
            price = _format(order.limit_price)
            size = _format(order.quantity)
            if (
                order.quantity < self.rules.minimum_quantity
                or not _divisible(order.quantity, self.rules.lot)
                or not _divisible(order.limit_price, self.rules.tick)
            ):
                raise ValueError("invalid increments")
        except ValueError:
            raise VenueRejected("order fails OKX Demo lot, tick or minimum validation") from None
        body = {
            **identity, "tdMode": "cash", "ordType": "limit",
            "side": order.side, "sz": size, "px": price,
        }
        acknowledgment = self._request("POST", "/api/v5/trade/order", body)
        venue_id = self._acknowledgment(acknowledgment, order.client_order_id, submit=True)
        return self._after_ack(order.client_order_id, order.symbol, venue_id, expected=order)

    def lookup(self, client_order_id: str, symbol: str) -> VenueOrder | None:
        return self._lookup(client_order_id, symbol)

    def _lookup(
        self, client_order_id: str, symbol: str, *, expected: OrderIntent | None = None
    ) -> VenueOrder | None:
        identity = self._identity(client_order_id, symbol)
        response = self._request("GET", "/api/v5/trade/order?" + urlencode(identity))
        if response.get("code") == "51603" and response.get("data") == []:
            return None
        row = _item(response)
        if (
            row.get("clOrdId") != client_order_id
            or row.get("instId") != symbol
            or row.get("instType") != "SPOT"
            or row.get("tdMode") != "cash"
            or row.get("ordType") != "limit"
        ):
            raise VenueUnavailable("OKX Demo lookup does not match the requested order")
        try:
            status = _STATES[str(row.get("state"))]
            filled = _decimal(row.get("accFillSz"), positive=False)
            ordered = _decimal(row.get("sz"))
            if expected is not None and (
                row.get("side") != expected.side
                or ordered != expected.quantity
                or _decimal(row.get("px")) != expected.limit_price
            ):
                raise ValueError("unexpected submitted order")
            raw_avg = row.get("avgPx")
            average = _decimal(raw_avg) if filled > 0 else None
            if (
                filled > ordered
                or (filled == 0 and raw_avg not in ("", "0"))
                or (status == "open" and filled != 0)
                or (status == "partially_filled" and not 0 < filled < ordered)
                or (status == "filled" and filled != ordered)
            ):
                raise ValueError("inconsistent fill state")
            venue_id = row.get("ordId")
            if not isinstance(venue_id, str) or not _VENUE_ID.fullmatch(venue_id):
                raise ValueError("invalid venue ID")
        except (KeyError, ValueError):
            raise VenueUnavailable("invalid or unknown OKX Demo order state") from None
        return VenueOrder(
            client_order_id, symbol,
            cast(OrderStatus, status),
            filled, average, venue_id,
        )

    def cancel(self, client_order_id: str, symbol: str) -> VenueOrder:
        identity = self._identity(client_order_id, symbol)
        acknowledgment = self._request("POST", "/api/v5/trade/cancel-order", identity)
        venue_id = self._acknowledgment(acknowledgment, client_order_id, submit=False)
        # A cancel acknowledgment is not itself a terminal cancellation.
        return self._after_ack(client_order_id, symbol, venue_id)

    @staticmethod
    def _acknowledgment(response: dict[str, object], client_order_id: str, *, submit: bool) -> str:
        data = response.get("data")
        if not isinstance(data, list) or len(data) != 1 or not isinstance(data[0], dict):
            raise VenueUnavailable("ambiguous OKX Demo acknowledgment")
        row = data[0]
        if row.get("clOrdId") != client_order_id:
            raise VenueUnavailable("OKX Demo acknowledgment has mismatched client ID")
        code = row.get("sCode")
        if submit and isinstance(code, str) and code in _ORDER_REJECTS:
            raise VenueRejected("confirmed OKX Demo order validation rejection")
        venue_id = row.get("ordId")
        if (
            response.get("code") != "0"
            or code != "0"
            or not isinstance(venue_id, str)
            or not _VENUE_ID.fullmatch(venue_id)
        ):
            raise VenueUnavailable("unconfirmed OKX Demo acknowledgment")
        return venue_id

    def _after_ack(
        self, client_order_id: str, symbol: str, venue_id: str, *, expected: OrderIntent | None = None
    ) -> VenueOrder:
        order = self._lookup(client_order_id, symbol, expected=expected)
        if order is None:
            raise VenueUnavailable("acknowledged OKX Demo order is not yet visible")
        if order.venue_order_id != venue_id:
            raise VenueUnavailable("OKX Demo acknowledgment and lookup reference different orders")
        return order
