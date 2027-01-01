"""Offline RX-02 clock, funding normalization and preregistration checks."""

import hashlib
import json
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, Inexact, localcontext
from pathlib import Path

SPEC = Path(__file__).parent / "examples/agent-lab/rx-protocol.json"
# Bump the protocol version and review the diff before changing the preregistration.
FROZEN = "1f69fdec3cee79240f314836f3c699c21ac40aa399ee11cce6fb6416b71484a3"
HOUR = timedelta(hours=1)


def protocol(path: Path = SPEC) -> dict:
    raw = path.read_bytes().replace(b"\r\n", b"\n")
    if hashlib.sha256(raw).hexdigest() != FROZEN:
        raise ValueError("unrecognized RX protocol")
    return json.loads(raw)


def utc(value: str) -> datetime:
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?Z", value):
        raise ValueError("expected UTC timestamp")
    try:
        return datetime.fromisoformat(value[:-1]).replace(tzinfo=timezone.utc)
    except ValueError:
        raise ValueError("invalid UTC timestamp") from None


@dataclass(frozen=True)
class Flow:
    at: datetime
    currency: str
    native: Decimal
    eur: Decimal


@dataclass(frozen=True)
class Window:
    start: datetime
    cutoff: datetime
    flows: tuple[Flow, ...]


# Price in EUR per native unit, and the time when it became known.
Quote = Callable[[str, datetime], tuple[Decimal, datetime] | None]


def prepare(
    rows: Iterable[Mapping[str, str]], *, earliest_event: str, balance_metadata: Mapping[str, str], quote: Quote
) -> Window:
    """Bind the RX-01 funding stream to the verified ledger start and private balance snapshot."""
    spec = protocol()
    start = utc(earliest_event)
    cutoff = utc(balance_metadata["timestamp"])
    if cutoff.date().isoformat() != spec["snapshot_utc_day"] or cutoff < start:
        raise ValueError("snapshot outside protocol")
    max_age = timedelta(seconds=spec["quality"]["max_mark_age_seconds"])
    flows = []
    for row in rows:
        if set(row) != {"available_at", "kind", "currency", "amount"} or not all(
            isinstance(value, str) for value in row.values()
        ):
            raise ValueError("expected funding-only record")
        at = utc(row["available_at"])
        kind, currency, amount = row["kind"], row["currency"], row["amount"]
        if not start <= at <= cutoff or (kind == "opening" and at != start):
            raise ValueError("funding outside window")
        if kind not in {"opening", "deposit", "withdrawal"} or not re.fullmatch(r"[A-Z0-9]+", currency):
            raise ValueError("invalid funding type or currency")
        if not re.fullmatch(r"(?:0|[1-9][0-9]*)(?:\.[0-9]+)?", amount) or Decimal(amount) <= 0:
            raise ValueError("expected positive decimal amount")
        native = Decimal(amount) if kind != "withdrawal" else Decimal(amount).copy_negate()
        rate = Decimal(1)
        if currency != "EUR":
            mark = quote(currency, at)
            if mark is None:
                raise ValueError("missing funding mark")
            rate, known = mark
            if not rate.is_finite() or rate <= 0 or not timedelta(0) <= at - known <= max_age:
                raise ValueError("invalid or noncausal funding mark")
        with localcontext() as ctx:
            # RX-01 supports 48 significant digits per amount. Never round a conversion silently.
            ctx.prec = max(96, len(native.as_tuple().digits) + len(rate.as_tuple().digits))
            ctx.traps[Inexact] = True
            flows.append(Flow(at, currency, native, native * rate))
    if not flows:
        raise ValueError("empty funding stream")
    return Window(start, cutoff, tuple(sorted(flows, key=lambda flow: flow.at)))


def first_open(available: datetime) -> datetime:
    """First hourly open strictly after a receipt or completed decision."""
    if available.tzinfo != timezone.utc:
        raise ValueError("UTC required")
    return available.replace(minute=0, second=0, microsecond=0) + HOUR


def cash_at(window: Window, at: datetime) -> Decimal:
    """Cash baseline after same-time settlements, never a strategy's spendable balance."""
    if not window.start <= at <= window.cutoff:
        raise ValueError("outside window")
    values = [flow.eur for flow in window.flows if flow.at <= at]
    if not values:
        return Decimal(0)
    with localcontext() as ctx:
        width = max(v.adjusted() for v in values) - min(v.as_tuple().exponent for v in values) + 1
        if width > 4096:
            raise ValueError("unsupported funding precision")
        ctx.prec = max(96, width + len(str(len(values))))
        ctx.traps[Inexact] = True
        return sum(values, Decimal(0))


def daily_budget(free_eur: Decimal, at: datetime) -> Decimal:
    """Maximum new matched tranche including fees, after reservations and withdrawals."""
    spec = protocol()
    if at.tzinfo != timezone.utc or at != at.replace(
        hour=spec["clock"]["decision_hour_utc"], minute=0, second=0, microsecond=0
    ):
        raise ValueError("outside daily clock")
    if not free_eur.is_finite() or free_eur < 0:
        raise ValueError("unfunded liability")
    return min(free_eur, Decimal(spec["matched"]["daily_cap_eur"]))
