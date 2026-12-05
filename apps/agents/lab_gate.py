"""Chronological, paper-only Agent Lab holdout gate. Never promotes a policy."""

import argparse
import csv
import re
import sys
from collections.abc import Callable
from decimal import Decimal, localcontext
from pathlib import Path

from .lab import MAX_INPUT_BYTES, compare, read_input, validate_bars
from .paper import Bar, InvalidInput, decimal_text, hash_bytes, json_bytes, load_json, parse_decimal, read_bars

_COMPARE_KEYS = {
    "version", "symbol", "initial_cash", "contribution", "every_bars", "max_deferral_bars",
    "fee_fraction", "slippage_fraction", "rule_dip_fraction", "agent_actions",
}
_THRESHOLD_KEYS = {"min_bars", "min_return_advantage", "min_drawdown_reduction", "max_return_shortfall"}
_METRICS = {"twr", "max_drawdown", "mean_exposure", "final_equity", "fees"}
_DECIMAL = re.compile(r"-?(?:0|[1-9][0-9]{0,40})(?:\.[0-9]{1,128})?")


def _mapping(raw: object, keys: set[str], context: str) -> dict:
    if not isinstance(raw, dict) or set(raw) != keys:
        raise InvalidInput(f"{context} requires exactly: {', '.join(sorted(keys))}")
    return raw


def _window(raw: object, length: int, minimum: int, label: str) -> tuple[int, int]:
    if not isinstance(raw, list) or len(raw) != 2 or any(type(i) is not int for i in raw):
        raise InvalidInput(f"{label} must be [integer start, integer end]")
    start, end = raw
    if not 0 <= start < end <= length or end - start < minimum:
        raise InvalidInput(f"{label} is outside the data or shorter than the minimum of {minimum} bars")
    return start, end


def _metrics(comparison: dict, participant: str) -> dict[str, str]:
    try:
        values = comparison["participants"][participant]["metrics"]
        result = {key: values[key] for key in _METRICS if key != "twr"}
        result["twr"] = values["twr"]
    except (KeyError, TypeError) as error:
        raise InvalidInput(f"missing comparator metrics for {participant}") from error
    if any(not isinstance(value, str) or _DECIMAL.fullmatch(value) is None for value in result.values()):
        raise InvalidInput(f"invalid comparator metrics for {participant}")
    if not (Decimal(result["twr"]) >= -1
            and all(0 <= Decimal(result[key]) <= 1 for key in ("max_drawdown", "mean_exposure"))
            and all(Decimal(result[key]) >= 0 for key in ("final_equity", "fees"))):
        raise InvalidInput(f"out-of-range comparator metrics for {participant}")
    return result


def _compute(
    bars: list[Bar],
    bounds: tuple[int, int],
    lab_spec: dict,
    comparator: Callable,
) -> tuple[str, dict[str, dict[str, str]]]:
    start, end = bounds
    segment = bars[start:end]
    # Hash only the window content, plus domain and absolute half-open bounds.
    # Training has no dependency on the prices or proposals after its end.
    digest = hash_bytes(json_bytes({
        "domain": "qbt.agent_lab.window.v1",
        "bounds": [start, end],
        "bars": [[b.time, decimal_text(b.open), decimal_text(b.close)] for b in segment],
    }))
    result = comparator(segment, digest, {**lab_spec, "agent_actions": lab_spec["agent_actions"][start:end]})
    if not isinstance(result, dict) or type(result.get("schema_version")) is not int or result["schema_version"] != 1:
        raise InvalidInput("unsupported comparator artifact version")
    return digest, {name: _metrics(result, name) for name in ("dca", "rule", "agent")}


def evaluate(
    bars: list[Bar],
    data_sha: str,
    spec: object,
    *,
    comparator: Callable | None = None,
) -> dict:
    """Select one challenger on training data and assess it on every holdout."""
    validate_bars(bars, data_sha)
    raw = _mapping(spec, {"version", "lab_spec", "train", "holdouts", "thresholds"}, "gate spec")
    lab_spec = _mapping(raw["lab_spec"], _COMPARE_KEYS, "lab_spec")
    if any(type(s["version"]) is not int or s["version"] != 1 for s in (raw, lab_spec)):
        raise InvalidInput("unsupported gate or comparator spec version")
    actions = lab_spec["agent_actions"]
    if (not isinstance(actions, list) or len(actions) != len(bars)
            or any(action not in ("buy", "defer") for action in actions)):
        raise InvalidInput("lab_spec must have one buy/defer action per source bar")
    limits = _mapping(raw["thresholds"], _THRESHOLD_KEYS, "thresholds")
    minimum = limits["min_bars"]
    horizon = lab_spec["max_deferral_bars"]
    if type(horizon) is not int or horizon < 0:
        raise InvalidInput("max_deferral_bars must be a nonnegative integer")
    if type(minimum) is not int or not max(3, horizon + 2) <= minimum <= len(bars):
        raise InvalidInput("min_bars must allow a full deferral cycle and at least three bars")
    advantage = parse_decimal(limits["min_return_advantage"], "min_return_advantage", positive=True)
    improvement = parse_decimal(limits["min_drawdown_reduction"], "min_drawdown_reduction", positive=True)
    shortfall = parse_decimal(limits["max_return_shortfall"], "max_return_shortfall")
    if not all(t <= 1 for t in (advantage, improvement, shortfall)):
        raise InvalidInput("thresholds must be fractions between 0 and 1")

    train = _window(raw["train"], len(bars), minimum, "train")
    windows = raw["holdouts"]
    if not isinstance(windows, list) or not 2 <= len(windows) <= 16:
        raise InvalidInput("declare between two and sixteen holdouts")
    holdouts = [_window(item, len(bars), minimum, "holdout") for item in windows]
    for previous, following in zip([train, *holdouts[:-1]], holdouts, strict=True):
        if previous[1] > following[0]:
            raise InvalidInput("training and holdouts must be chronologically ordered and disjoint")
    if comparator is None:
        comparator = compare

    with localcontext() as ctx:
        ctx.prec = 200
        train_sha, scores = _compute(bars, train, lab_spec, comparator)
        selected = min(("rule", "agent"), key=lambda name: (
            -Decimal(scores[name]["twr"]), Decimal(scores[name]["max_drawdown"]), name != "rule",
        ))
        results = []
        for bounds in holdouts:
            win_sha, win_scores = _compute(bars, bounds, lab_spec, comparator)
            baseline, challenger = win_scores["dca"], win_scores[selected]
            gain = Decimal(challenger["twr"]) - Decimal(baseline["twr"])
            reduction = Decimal(baseline["max_drawdown"]) - Decimal(challenger["max_drawdown"])
            if gain >= advantage:
                passed, reason = True, "return_advantage"
            elif reduction >= improvement and gain >= -shortfall:
                passed, reason = True, "drawdown_reduction_with_bounded_shortfall"
            elif reduction >= improvement:
                passed, reason = False, "excess_return_shortfall"
            else:
                passed, reason = False, "neither_threshold_met"
            results.append({
                "window": list(bounds),
                "dataset_sha256": win_sha,
                "baseline": baseline,
                "challenger": challenger,
                "return_advantage": decimal_text(gain),
                "drawdown_reduction": decimal_text(reduction),
                "passed": passed,
                "reason": reason,
            })
    return {
        "schema_version": 1,
        "kind": "agent_lab_shadow_gate",
        "dataset_sha256": data_sha,
        "spec": raw,
        "selected": selected,
        "verdict": "review" if all(item["passed"] for item in results) else "reject",
        "train": {"window": list(train), "dataset_sha256": train_sha, "scores": scores},
        "holdouts": results,
        "automatic_promotion": False,
    }


def encode(report: dict) -> bytes:
    return json_bytes(report) + b"\n"


def verify(
    bars: list[Bar],
    data_sha: str,
    report: bytes,
    *,
    comparator: Callable | None = None,
) -> bytes:
    saved = load_json(report.decode("utf-8"))
    if not isinstance(saved, dict) or saved.get("kind") != "agent_lab_shadow_gate":
        raise InvalidInput("not an Agent Lab gate report")
    if saved.get("dataset_sha256") != data_sha:
        raise InvalidInput("gate report dataset mismatch")
    rebuilt = encode(evaluate(bars, data_sha, saved.get("spec"), comparator=comparator))
    if rebuilt != report:
        raise InvalidInput("gate report differs from canonical offline reevaluation")
    return rebuilt


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("run", "verify"):
        command = commands.add_parser(name)
        command.add_argument("--bars", type=Path, required=True)
        command.add_argument("--spec" if name == "run" else "--report", type=Path, required=True)
    args = parser.parse_args()
    try:
        bars, digest = read_bars(args.bars, max_bytes=MAX_INPUT_BYTES)
        if args.command == "run":
            spec = load_json(read_input(args.spec, max_bytes=MAX_INPUT_BYTES).decode("utf-8"))
            out = encode(evaluate(bars, digest, spec))
        else:
            out = verify(bars, digest, read_input(args.report, max_bytes=MAX_INPUT_BYTES))
        sys.stdout.buffer.write(out)
    except (OSError, ValueError, csv.Error, ArithmeticError, RecursionError) as error:
        parser.exit(2, f"lab gate: {error}\n")


if __name__ == "__main__":
    main()
