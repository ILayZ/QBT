"""Offline Agent Lab comparison with identical external cash flows."""

import argparse
import csv
import re
from collections.abc import Generator
from dataclasses import dataclass
from datetime import datetime
from decimal import (
    ROUND_DOWN,
    ROUND_HALF_EVEN,
    Context,
    Decimal,
    DivisionByZero,
    InvalidOperation,
    Overflow,
    localcontext,
)
from pathlib import Path
from sys import stdout

from .paper import (
    MAX_BARS,
    ONE,
    SYMBOL,
    ZERO,
    Bar,
    InvalidInput,
    decimal_text,
    json_bytes,
    load_json,
    parse_decimal,
    read_bars,
)

SCHEMA_VERSION = 2
COMPARISON_KIND = "qbt.agent_lab.comparison"
MAX_DECISIONS_PER_POLICY = 50_000
# Each bar has one observation, and can introduce at most one contribution
# one eventual fill/dust, and one idle proposal per policy.
MAX_EVENTS_PER_POLICY = 4 * MAX_BARS + MAX_DECISIONS_PER_POLICY
MAX_ARTIFACT_BYTES = 64 * 1024 * 1024
MAX_INPUT_BYTES = 2 * 1024 * 1024
QUANTITY_STEP = Decimal("0.00000001")
METRIC_STEP = Decimal("0.000000000001")
SPEC_FIELDS = {
    "version", "symbol", "initial_cash", "contribution", "every_bars", "max_deferral_bars",
    "fee_fraction", "slippage_fraction", "rule_dip_fraction", "agent_actions",
}


@dataclass(frozen=True)
class Contribution:
    start: int
    due_at_close: int


def validate_bars(bars: list[Bar], data_sha: str) -> None:
    if not isinstance(data_sha, str) or re.fullmatch(r"[a-f0-9]{64}", data_sha) is None:
        raise InvalidInput("data fingerprint must be SHA-256")
    validate_bar_values(bars)


def validate_bar_values(bars: list[Bar]) -> None:
    if not 2 <= len(bars) <= MAX_BARS:
        raise InvalidInput(f"comparison requires between 2 and {MAX_BARS} bars")
    prior = None
    for bar in bars:
        if (
            not isinstance(bar, Bar)
            or not isinstance(bar.timestamp, datetime)
            or bar.timestamp.utcoffset() is None
            or (prior is not None and bar.timestamp <= prior)
        ):
            raise InvalidInput("bar timestamps must be timezone aware and strictly increase")
        for value in (bar.open, bar.close):
            if not isinstance(value, Decimal) or not value.is_finite() or not ZERO < value < Decimal("1e12"):
                raise InvalidInput("bar prices must be positive bounded fixed-point decimals")
            if value.as_tuple().exponent < -8:
                raise InvalidInput("bar prices allow at most eight decimal places")
        prior = bar.timestamp


def validate_spec(raw: object, size: int) -> dict:
    if (
        not isinstance(raw, dict) or set(raw) != SPEC_FIELDS
        or type(raw.get("version")) is not int or raw["version"] != 1
    ):
        raise InvalidInput("expected the exact Agent Lab version 1 specification fields")
    if not isinstance(raw["symbol"], str) or not SYMBOL.fullmatch(raw["symbol"]):
        raise InvalidInput("symbol must be uppercase and valid")
    if type(raw["every_bars"]) is not int or not 1 <= raw["every_bars"] <= MAX_BARS:
        raise InvalidInput("every_bars must be a positive bounded integer")
    if type(raw["max_deferral_bars"]) is not int or not 0 <= raw["max_deferral_bars"] <= size - 2:
        raise InvalidInput("max_deferral_bars must allow at least one full contribution cycle")
    actions = raw["agent_actions"]
    if (
        not isinstance(actions, list) or len(actions) != size
        or any(action not in ("buy", "defer") for action in actions)
    ):
        raise InvalidInput("agent_actions must contain one buy or defer string per bar")
    values = {}
    for key in ("initial_cash", "contribution", "fee_fraction", "slippage_fraction", "rule_dip_fraction"):
        values[key] = parse_decimal(raw[key], key, positive=key in {"initial_cash", "contribution"})
    if any(values[key] >= ONE for key in ("fee_fraction", "slippage_fraction", "rule_dip_fraction")):
        raise InvalidInput("fee, slippage and rule dip fractions must be below one")
    return {**raw, "agent_actions": list(actions), **{key: decimal_text(value) for key, value in values.items()}}


def _simulate(
    bars: list[Bar], spec: dict, schedule: tuple[Contribution, ...], policy: str, *,
    audit_idle: bool, valuation_only: frozenset[str],
) -> dict:
    frames = policy_frames(bars, spec, schedule, policy, audit_idle=audit_idle, valuation_only=valuation_only)
    events = []
    while True:
        try:
            events.extend(next(frames))
        except StopIteration as done:
            return {"metrics": done.value, "events": events}


def policy_frames(
    bars: list[Bar], spec: dict, schedule: tuple[Contribution, ...], policy: str, *,
    audit_idle: bool, valuation_only: frozenset[str] = frozenset(),
) -> Generator[list[dict], None, dict]:
    """Advance a validated simulation one bar per next(), returning final metrics on exhaustion.

    The agent reads only the current action slot at each close. The caller can
    fill it just before advancing. Never suspend inside the decimal context.
    """
    n = len(bars)
    cash = Decimal(spec["initial_cash"])
    contribution = Decimal(spec["contribution"])
    fee_fraction = Decimal(spec["fee_fraction"])
    slippage_fraction = Decimal(spec["slippage_fraction"])
    rule_dip = Decimal(spec["rule_dip_fraction"])
    quantity = exposure_sum = fees = slippage = invested = drawdown = ZERO
    peak = twr = ONE
    previous_equity = equity = cash
    starts = {item.start: item for item in schedule}
    pending: list[Contribution] = []
    queued: list[Contribution] = []
    fill_count = forced_count = dust_count = 0

    def emit(idx: int, kind: str, **fields: object) -> None:
        events.append({"bar": idx, "timestamp": bars[idx].time, "event": kind, **fields})

    arithmetic = Context(
        prec=64, rounding=ROUND_HALF_EVEN, traps=[InvalidOperation, DivisionByZero, Overflow],
    )
    for i, bar in enumerate(bars):
        events: list[dict] = []
        with localcontext(arithmetic):
            # External contributions arrive at the open. Isolate the previous-close
            # to current-open return before introducing the external cash.
            open_equity = cash + quantity * bar.open
            flow = contribution if i in starts else ZERO
            if flow:
                cash += flow
                part = starts[i]
                pending.append(part)
                emit(i, "contribution", amount=decimal_text(flow), contribution_bar=i,
                     due_bar=part.due_at_close + 1)

            if queued and bar.time in valuation_only:
                raise RuntimeError("attempted fill on a valuation-only hour")
            for item in queued:
                price = bar.open * (ONE + slippage_fraction)
                unit_total = price * (ONE + fee_fraction)
                fill_qty = (contribution / unit_total).quantize(QUANTITY_STEP, rounding=ROUND_DOWN)
                if fill_qty == ZERO:
                    dust_count += 1
                    emit(i, "dust", contribution_bar=item.start, amount=decimal_text(contribution))
                    continue
                notional = fill_qty * price
                fee = notional * fee_fraction
                cash -= notional + fee
                quantity += fill_qty
                invested += notional
                fees += fee
                slippage += fill_qty * (price - bar.open)
                fill_count += 1
                emit(i, "fill", contribution_bar=item.start, due_bar=item.due_at_close + 1,
                     open=decimal_text(bar.open), price=decimal_text(price), quantity=decimal_text(fill_qty),
                     notional=decimal_text(notional), fee=decimal_text(fee), cash_after=decimal_text(cash))
            queued = []

            equity = cash + quantity * bar.close
            twr *= (open_equity / previous_equity) * (equity / (open_equity + flow))
            previous_equity = equity
            peak = max(peak, twr)
            drawdown = max(drawdown, (peak - twr) / peak)
            exposure = quantity * bar.close / equity
            exposure_sum += exposure
            emit(i, "observation", open=decimal_text(bar.open), close=decimal_text(bar.close),
                 cash=decimal_text(cash), quantity=decimal_text(quantity), equity=decimal_text(equity),
                 exposure=decimal_text(exposure.quantize(METRIC_STEP)),
                 twr_index=decimal_text(twr.quantize(METRIC_STEP)))

            action = (
                "buy" if policy == "dca"
                else ("buy" if bar.close <= bar.open * (ONE - rule_dip) else "defer") if policy == "rule"
                else spec["agent_actions"][i]
            )
            if audit_idle and not pending:
                emit(i, "proposal", proposal=action, outcome="idle", reason="no_pending_contribution")
            held = []
            for item in pending:
                forced = action == "defer" and i == item.due_at_close
                approved = action == "buy" or forced
                emit(i, "decision", contribution_bar=item.start, due_bar=item.due_at_close + 1,
                     **({} if audit_idle else {"action": action}),
                     proposal=action, outcome="buy" if approved else "defer",
                     reason="deadline" if forced else "policy",
                     execute_bar=i + 1 if approved else None)
                if approved:
                    queued.append(item)
                    forced_count += forced
                else:
                    held.append(item)
            pending = held
        yield events

    with localcontext(arithmetic):
        if pending or queued:
            raise RuntimeError("comparison left an unresolved contribution")
        metrics = {
            "final_equity": decimal_text(equity),
            "max_drawdown": decimal_text(drawdown.quantize(METRIC_STEP)),
            "mean_exposure": decimal_text((exposure_sum / n).quantize(METRIC_STEP)),
            "fees": decimal_text(fees),
            "slippage_cost": decimal_text(slippage),
            "contributed": decimal_text(contribution * len(schedule)),
            "gross_invested": decimal_text(invested),
            "twr": decimal_text((twr - ONE).quantize(METRIC_STEP)),
            "fills": fill_count,
            "forced": forced_count,
            "dust": dust_count,
        }
    return metrics


def contribution_schedule(size: int, spec: dict, start_bar: int) -> tuple[Contribution, ...]:
    """Build the local schedule, keeping the contribution calendar on absolute bars."""
    every = spec["every_bars"]
    horizon = spec["max_deferral_bars"]
    last_possible = size - horizon - 2
    first = (-start_bar) % every
    return tuple(Contribution(i, i + horizon) for i in range(first, last_possible + 1, every))


def checked_schedule(size: int, spec: dict, start_bar: int) -> tuple[Contribution, ...]:
    """Apply the comparator's capacity limits to a validated spec."""
    if type(start_bar) is not int or not 0 <= start_bar <= MAX_BARS - size:
        raise InvalidInput("start_bar must fit the bounded source bar indices")
    scheduled = contribution_schedule(size, spec, start_bar)
    if not scheduled:
        raise InvalidInput("window contains no aligned contribution with a complete deferral cycle")
    if len(scheduled) * (spec["max_deferral_bars"] + 1) > MAX_DECISIONS_PER_POLICY:
        raise InvalidInput(f"comparison may exceed {MAX_DECISIONS_PER_POLICY} decisions per policy")
    return scheduled


def check_valuation_windows(bars: list[Bar], schedule: tuple[Contribution, ...],
                            valuation_only: frozenset[str]) -> None:
    if valuation_only and any(
        bars[i].time in valuation_only
        for item in schedule
        for i in range(item.start, item.due_at_close + 2)
    ):
        raise InvalidInput("a contribution or possible execution overlaps a valuation-only hour")


def compare(bars: list[Bar], data_sha: str, spec: dict, *, start_bar: int = 0,
            valuation_only: frozenset[str] = frozenset()) -> dict:
    """Compare three isolated policies, returning a versioned offline artifact."""
    return _compare(bars, data_sha, spec, SCHEMA_VERSION, start_bar, valuation_only)


def _compare(bars: list[Bar], data_sha: str, spec: dict, schema_version: int, start_bar: int,
             valuation_only: frozenset[str] = frozenset()) -> dict:
    validate_bars(bars, data_sha)
    spec = validate_spec(spec, len(bars))
    scheduled = checked_schedule(len(bars), spec, start_bar)
    check_valuation_windows(bars, scheduled, valuation_only)
    return {
        "schema_version": schema_version,
        "kind": COMPARISON_KIND,
        "spec": spec,
        "dataset": {
            "sha256": data_sha, "bars": len(bars), "first": bars[0].time, "last": bars[-1].time,
            **({"start_bar": start_bar} if schema_version >= 2 else {}),
        },
        "schedule": [{"bar": p.start, "due_bar": p.due_at_close + 1} for p in scheduled],
        "participants": {
            policy: _simulate(bars, spec, scheduled, policy, audit_idle=schema_version >= 2,
                              valuation_only=valuation_only)
            for policy in ("dca", "rule", "agent")
        },
    }


def read_input(path: Path, *, max_bytes: int) -> bytes:
    with path.open("rb") as file:
        data = file.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise InvalidInput("Agent Lab input exceeds the file size limit")
    return data


def encode_comparison(artifact: dict) -> bytes:
    data = json_bytes(artifact) + b"\n"
    if len(data) > MAX_ARTIFACT_BYTES:
        raise InvalidInput("comparison exceeds the artifact size limit; use a shorter window")
    return data


def verify_report(bars: list[Bar], data_sha: str, report: bytes) -> bytes:
    """Reconstruct the exact artifact from its spec and unchanged input data."""
    artifact = load_json(report.decode("utf-8"))
    if not isinstance(artifact, dict) or not isinstance(artifact.get("spec"), dict):
        raise InvalidInput("report must be a versioned Agent Lab comparison")
    version = artifact.get("schema_version")
    if type(version) is not int or version not in (1, SCHEMA_VERSION):
        raise InvalidInput("unsupported Agent Lab comparison schema version")
    dataset = artifact.get("dataset")
    if not isinstance(dataset, dict):
        raise InvalidInput("comparison dataset must be an object")
    start = dataset.get("start_bar") if version >= 2 else 0
    encoded = encode_comparison(_compare(bars, data_sha, artifact["spec"], version, start))
    if encoded != report:
        raise InvalidInput("report does not match the dataset or deterministic replay")
    return encoded


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for command, option in (("run", "--spec"), ("replay", "--report")):
        child = sub.add_parser(command)
        child.add_argument("--bars", type=Path, required=True)
        child.add_argument(option, type=Path, required=True)
    args = parser.parse_args()
    try:
        bars, digest = read_bars(args.bars, max_bytes=MAX_INPUT_BYTES)
        if args.command == "run":
            spec = load_json(read_input(args.spec, max_bytes=MAX_INPUT_BYTES).decode("utf-8"))
            data = encode_comparison(compare(bars, digest, spec))
        else:
            data = verify_report(bars, digest, read_input(args.report, max_bytes=MAX_ARTIFACT_BYTES))
        stdout.buffer.write(data)
    except (ValueError, OSError, ArithmeticError, csv.Error, RecursionError) as exc:
        parser.exit(2, f"Agent Lab: {exc}\n")


if __name__ == "__main__":
    main()
