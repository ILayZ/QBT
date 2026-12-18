"""Small, paper-only protocol shared by the runtime and venue adapters."""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Literal, Protocol

OrderSide = Literal["buy", "sell"]
OrderStatus = Literal["open", "partially_filled", "filled", "canceled", "rejected"]


class VenueError(RuntimeError):
    """The paper venue did not produce a usable answer."""


class VenueUnavailable(VenueError):
    """The outcome is unknown or temporarily unavailable; reconcile before retry."""


class VenueAccountMismatch(VenueUnavailable):
    """A trusted account response positively mismatched its configured paper-account pin.

    In submit(), adapters MUST raise this only before any order-creating
    request. Do not use this for missing/malformed identity or transport errors.
    """


class VenuePreflightFailed(VenueUnavailable):
    """Positive proof that the current invocation attempted no order-creating request.

    Every adapter MUST raise this only for a failed read before attempting any
    order-creating request. Errors from issuing or parsing a write are ambiguous
    unless there is separate confirmed venue evidence; do not use this exception
    for them. The runtime may release the reservation on this proof.
    """

    def __init__(self, stage: Literal["account", "asset", "clock", "position"]):
        if stage not in ("account", "asset", "clock", "position"):
            raise ValueError("Invalid submission preflight stage")
        self.stage = stage
        super().__init__(f"Paper submission {stage} preflight failed before POST")


class VenueOrderReportUnusable(VenueUnavailable):
    """A pinned paper account returned the exact requested ID, but no usable order snapshot."""


class VenueRejected(VenueError):
    """The venue confirmed that it rejected this operation."""


class VenueSubmissionExpired(VenueError):
    """The trusted adapter blocked an expired order before initiating its POST."""


@dataclass(frozen=True)
class OrderIntent:
    """A limit order already approved by deterministic runtime policy."""

    client_order_id: str
    symbol: str
    side: OrderSide
    quantity: Decimal
    limit_price: Decimal
    submission_deadline: datetime | None = None


@dataclass(frozen=True)
class VenueOrder:
    """Venue snapshot with cumulative fills, not an incremental fill event."""

    client_order_id: str
    symbol: str
    status: OrderStatus
    filled_quantity: Decimal
    average_fill_price: Decimal | None = None
    venue_order_id: str | None = None


class PaperVenue(Protocol):
    """Execution capability for simulated funds only."""

    def submit(self, order: OrderIntent) -> VenueOrder: ...

    def lookup(self, client_order_id: str, symbol: str) -> VenueOrder | None: ...

    def cancel(self, client_order_id: str, symbol: str) -> VenueOrder: ...
