"""Single-instrument closed-bar replay. No real orders or network dependencies."""

import csv
import io
import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, Inexact, localcontext
from hashlib import sha256
from pathlib import Path
from typing import Protocol

SCHEMA_VERSION = 1
QUANTITY_STEP = Decimal("0.00000001")
ZERO = Decimal(0)
ONE = Decimal(1)
MAX_BARS = 10_000
FIXED_DECIMAL = re.compile(r"(?:0|[1-9][0-9]{0,11})(?:\.[0-9]{1,8})?")
RFC3339 = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])"
)
SYMBOL = re.compile(r"[A-Z0-9][A-Z0-9._/-]{0,31}")


class InvalidInput(ValueError):
    """Invalid or inconsistent local input."""


def parse_decimal(value: object, field: str, *, positive: bool = False) -> Decimal:
    if not isinstance(value, str) or FIXED_DECIMAL.fullmatch(value) is None:
        raise InvalidInput(f"{field} must be a nonnegative fixed-point decimal string")
    number = Decimal(value)
    if positive and number == ZERO:
        raise InvalidInput(f"{field} must be positive")
    return number


def decimal_text(value: Decimal) -> str:
    if value == ZERO:
        return "0"
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def hash_bytes(value: bytes) -> str:
    return sha256(value).hexdigest()


def verify_digest(data: bytes, expected: str | None) -> None:
    if expected is not None and (not re.fullmatch(r"[a-f0-9]{64}", expected) or hash_bytes(data) != expected):
        raise InvalidInput("journal does not match the externally supplied SHA-256")


def json_bytes(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=True, separators=(",", ":"), sort_keys=True).encode("ascii")


def load_json(text: str) -> object:
    def unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
        result = {}
        for key, value in pairs:
            if key in result:
                raise InvalidInput(f"duplicate JSON key {key!r}")
            result[key] = value
        return result

    def reject_constant(value: str) -> None:
        raise InvalidInput(f"invalid JSON constant {value!r}")

    return json.loads(text, object_pairs_hook=unique, parse_constant=reject_constant)


@dataclass(frozen=True)
class Bar:
    timestamp: datetime
    open: Decimal
    close: Decimal

    @property
    def time(self) -> str:
        return self.timestamp.isoformat().replace("+00:00", "Z")


def read_bars(path: Path, *, max_bytes: int | None = None) -> tuple[list[Bar], str]:
    if max_bytes is None:
        data = path.read_bytes()
    else:
        with path.open("rb") as file:
            data = file.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise InvalidInput("bars CSV exceeds the input size limit")
    rows = csv.reader(io.StringIO(data.decode("utf-8"), newline=""), strict=True)
    if next(rows, []) != ["timestamp", "open", "close"]:
        raise InvalidInput("bars header must be timestamp,open,close")
    bars: list[Bar] = []
    for line, row in enumerate(rows, start=2):
        if len(row) != 3 or RFC3339.fullmatch(row[0]) is None:
            raise InvalidInput(f"invalid bar at row {line}: expected a timestamp with offset, open, and close")
        try:
            timestamp = datetime.fromisoformat(row[0].replace("Z", "+00:00")).astimezone(timezone.utc)
        except (ValueError, OverflowError) as error:
            raise InvalidInput(f"invalid timestamp at row {line}") from error
        if bars and timestamp <= bars[-1].timestamp:
            raise InvalidInput(f"bar timestamps must strictly increase (row {line})")
        opening = parse_decimal(row[1], f"row {line} open", positive=True)
        closing = parse_decimal(row[2], f"row {line} close", positive=True)
        bars.append(Bar(timestamp, opening, closing))
        if len(bars) > MAX_BARS:
            raise InvalidInput(f"fixture limit is {MAX_BARS} bars")
    if not bars:
        raise InvalidInput("at least one bar is required")
    return bars, hash_bytes(data)


@dataclass(frozen=True)
class Settings:
    symbol: str
    initial_cash: Decimal
    max_weight: Decimal

    @classmethod
    def from_values(cls, symbol: object, initial_cash: object, max_weight: object) -> "Settings":
        if not isinstance(symbol, str) or SYMBOL.fullmatch(symbol) is None:
            raise InvalidInput("invalid uppercase instrument symbol")
        cash = parse_decimal(initial_cash, "initial_cash", positive=True)
        cap = parse_decimal(max_weight, "max_weight")
        if cap > ONE:
            raise InvalidInput("max_weight must be at most 1")
        return cls(symbol, cash, cap)


@dataclass(frozen=True)
class Proposal:
    target_weight: Decimal | None

    @classmethod
    def from_value(cls, raw: object) -> "Proposal":
        if isinstance(raw, dict):
            if raw == {"action": "hold"}:
                return cls(None)
            if set(raw) == {"action", "weight"} and raw["action"] == "target_weight":
                weight = parse_decimal(raw["weight"], "weight")
                if weight > ONE:
                    raise InvalidInput("target weight must be at most 1")
                return cls(weight)
        raise InvalidInput("expected a hold or target_weight proposal with no extra fields")

    def as_record(self) -> dict[str, str]:
        if self.target_weight is None:
            return {"action": "hold"}
        return {"action": "target_weight", "weight": decimal_text(self.target_weight)}


@dataclass(frozen=True)
class Snapshot:
    symbol: str
    bar_index: int
    closed_bar: Bar
    cash: Decimal
    quantity: Decimal
    equity: Decimal


class DecisionProvider(Protocol):
    def propose(self, snapshot: Snapshot) -> object: ...


@dataclass(frozen=True)
class ScriptedProvider:
    decisions: tuple[Proposal, ...]

    @classmethod
    def from_values(cls, values: object, bar_count: int) -> "ScriptedProvider":
        return cls(parse_decisions(values, bar_count))

    def propose(self, snapshot: Snapshot) -> dict[str, str]:
        return self.decisions[snapshot.bar_index].as_record()


def parse_decisions(values: object, bar_count: int) -> tuple[Proposal, ...]:
    if not isinstance(values, list) or len(values) != bar_count:
        raise InvalidInput("expected exactly one proposal per bar")
    return tuple(Proposal.from_value(value) for value in values)


@dataclass(frozen=True)
class PendingTarget:
    client_id: str
    weight: Decimal


def run_paper(bars: list[Bar], data_sha: str, settings: Settings, provider: DecisionProvider) -> bytes:
    return _simulate(bars, data_sha, settings, provider.propose)


def _simulate(
    bars: list[Bar], data_sha: str, settings: Settings, decide: Callable[[Snapshot], object]
) -> bytes:
    events: list[dict[str, object]] = []

    def emit(event: str, **fields: object) -> None:
        events.append({"schema_version": SCHEMA_VERSION, "seq": len(events), "event": event, **fields})

    emit(
        "run_started",
        symbol=settings.symbol,
        initial_cash=decimal_text(settings.initial_cash),
        max_weight=decimal_text(settings.max_weight),
        bars_sha256=data_sha,
        simulator="next_open_target_v1",
    )
    cash, quantity = settings.initial_cash, ZERO
    pending = None
    with localcontext() as context:
        context.prec = 64
        context.traps[Inexact] = True
        for index, bar in enumerate(bars):
            if pending is not None:
                open_equity = cash + quantity * bar.open
                # Floor to whole quantity steps without a rounded intermediate division.
                steps = (open_equity * pending.weight) // (bar.open * QUANTITY_STEP)
                desired = steps * QUANTITY_STEP
                delta = desired - quantity
                if delta:
                    cash -= delta * bar.open
                    quantity = desired
                    emit(
                        "paper_fill",
                        bar=index,
                        time=bar.time,
                        client_id=pending.client_id,
                        side="buy" if delta > ZERO else "sell",
                        quantity=decimal_text(abs(delta)),
                        price=decimal_text(bar.open),
                        cash_after=decimal_text(cash),
                        quantity_after=decimal_text(quantity),
                    )
                else:
                    emit("order_noop", bar=index, time=bar.time, client_id=pending.client_id)
                pending = None

            snapshot = Snapshot(settings.symbol, index, bar, cash, quantity, cash + quantity * bar.close)
            emit(
                "closed_bar",
                bar=index,
                time=bar.time,
                open=decimal_text(bar.open),
                close=decimal_text(bar.close),
                cash=decimal_text(snapshot.cash),
                quantity=decimal_text(snapshot.quantity),
                equity=decimal_text(snapshot.equity),
            )
            # Re-validate at the policy boundary before any new target can be queued.
            proposal = Proposal.from_value(decide(snapshot))
            emit("proposal", bar=index, time=bar.time, proposal=proposal.as_record())
            weight = proposal.target_weight
            if weight is None:
                emit("risk_decision", bar=index, outcome="hold")
            elif weight > settings.max_weight:
                emit("risk_decision", bar=index, outcome="reject", reason="max_weight_exceeded")
            else:
                emit("risk_decision", bar=index, outcome="allow")
                pending = PendingTarget(f"paper-{index}", weight)
                emit("order_queued", bar=index, client_id=pending.client_id, target_weight=decimal_text(weight))

        if pending is not None:
            emit("order_expired", client_id=pending.client_id, reason="no_next_bar")
        emit(
            "run_finished",
            cash=decimal_text(cash),
            quantity=decimal_text(quantity),
            equity=decimal_text(cash + quantity * bars[-1].close),
        )
    return b"".join(json_bytes(event) + b"\n" for event in events)


def replay_paper(bars: list[Bar], data_sha: str, journal: bytes) -> bytes:
    try:
        events = [load_json(line) for line in journal.decode("utf-8").splitlines()]
    except (UnicodeError, ValueError, RecursionError) as error:
        raise InvalidInput("invalid journal JSONL encoding or syntax") from error
    if not events or not all(isinstance(event, dict) for event in events):
        raise InvalidInput("expected a JSONL event journal")
    header = events[0]
    if header.get("event") != "run_started" or header.get("bars_sha256") != data_sha:
        raise InvalidInput("journal does not match the bar dataset")
    settings = Settings.from_values(header.get("symbol"), header.get("initial_cash"), header.get("max_weight"))
    decisions = parse_decisions(
        [event.get("proposal") for event in events if event.get("event") == "proposal"], len(bars)
    )
    reconstructed = _simulate(bars, data_sha, settings, lambda snapshot: decisions[snapshot.bar_index].as_record())
    if reconstructed != journal:
        raise InvalidInput("journal differs from replayed canonical events")
    return reconstructed
