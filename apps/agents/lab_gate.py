"""Chronological, paper-only Agent Lab holdout gate. Never promotes a policy."""

import argparse
import csv
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal, localcontext
from pathlib import Path

from . import lab_bootstrap
from .lab import MAX_INPUT_BYTES, compare, contribution_schedule, read_input, validate_bars, validate_spec
from .lab import SCHEMA_VERSION as LAB_SCHEMA_VERSION
from .paper import Bar, InvalidInput, decimal_text, hash_bytes, json_bytes, load_json, parse_decimal, read_bars

GATE_SCHEMA_VERSION = 2
BOOTSTRAP_SCHEMA_VERSION = 3
EVIDENCE_SCHEMA_VERSION = 4
SUPPORTED_GATE_VERSIONS = (1, GATE_SCHEMA_VERSION, BOOTSTRAP_SCHEMA_VERSION, EVIDENCE_SCHEMA_VERSION)
GATE_KIND = "qbt.agent_lab.shadow_gate"
LEGACY_GATE_KIND = "agent_lab_shadow_gate"
MAX_HOLDOUTS = 16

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
        result = {key: values[key] for key in _METRICS}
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
    schema_version: int,
) -> tuple[str, dict[str, dict[str, str]], dict]:
    start, end = bounds
    segment = bars[start:end]
    # Hash only the window content, plus domain and absolute half-open bounds.
    # Training has no dependency on the prices or proposals after its end.
    digest = hash_bytes(json_bytes({
        "domain": "qbt.agent_lab.window.v1",
        "bounds": [start, end],
        "bars": [[b.time, decimal_text(b.open), decimal_text(b.close)] for b in segment],
    }))
    result = comparator(
        segment, digest, {**lab_spec, "agent_actions": lab_spec["agent_actions"][start:end]},
        start_bar=start if schema_version >= 2 else 0,
    )
    version = result.get("schema_version") if isinstance(result, dict) else None
    if type(version) is not int or version not in (1, LAB_SCHEMA_VERSION):
        raise InvalidInput("unsupported comparator artifact version")
    return digest, {name: _metrics(result, name) for name in ("dca", "rule", "agent")}, result["participants"]


def uncovered_ranges(windows: list[tuple[int, int]], length: int) -> list[list[int]]:
    """Find omitted half-open ranges in already validated, ordered windows."""
    cursor = 0
    gaps = []
    for start, end in windows:
        if start > cursor:
            gaps.append([cursor, start])
        cursor = end
    if cursor < length:
        gaps.append([cursor, length])
    return gaps


def evaluate(
    bars: list[Bar],
    data_sha: str,
    spec: object,
    *,
    comparator: Callable | None = None,
    bootstrap_seed: int | None = None,
) -> dict:
    """Select one challenger on training data and assess it on every holdout."""
    if isinstance(spec, dict) and spec.get("version") == 2:
        if bootstrap_seed is not None:
            raise InvalidInput("gate spec v2 pins the bootstrap seed; omit --bootstrap-seed")
        return _evaluate(bars, data_sha, spec, comparator, EVIDENCE_SCHEMA_VERSION)
    config = lab_bootstrap.config(bootstrap_seed) if bootstrap_seed is not None else None
    version = BOOTSTRAP_SCHEMA_VERSION if config is not None else GATE_SCHEMA_VERSION
    return _evaluate(bars, data_sha, spec, comparator, version, config)


@dataclass(frozen=True)
class Evidence:
    seed: int
    min_holdouts: int
    min_total_holdout_bars: int


@dataclass(frozen=True)
class GatePlan:
    lab_spec: dict
    train: tuple[int, int]
    holdouts: list[tuple[int, int]]
    advantage: Decimal
    improvement: Decimal
    shortfall: Decimal
    evidence: Evidence | None


def validate_gate_plan(spec: object, length: int, *, aligned: bool = True) -> GatePlan:
    """Validate frozen windows and thresholds without evaluating any market data."""
    if not isinstance(spec, dict) or type(spec.get("version")) is not int or spec["version"] not in (1, 2):
        raise InvalidInput("unsupported gate spec version")
    version = spec["version"]
    keys = {"version", "lab_spec", "train", "holdouts", "thresholds"}
    raw = _mapping(spec, keys | ({"evidence"} if version == 2 else set()), "gate spec")
    lab_spec = validate_spec(raw["lab_spec"], length)
    limits = _mapping(raw["thresholds"], _THRESHOLD_KEYS, "thresholds")
    minimum = limits["min_bars"]
    horizon = lab_spec["max_deferral_bars"]
    if type(minimum) is not int or not max(3, horizon + 2) <= minimum <= length:
        raise InvalidInput("min_bars must allow a full deferral cycle and at least three bars")
    advantage = parse_decimal(limits["min_return_advantage"], "min_return_advantage", positive=True)
    improvement = parse_decimal(limits["min_drawdown_reduction"], "min_drawdown_reduction", positive=True)
    shortfall = parse_decimal(limits["max_return_shortfall"], "max_return_shortfall")
    if not all(t <= 1 for t in (advantage, improvement, shortfall)):
        raise InvalidInput("thresholds must be fractions between 0 and 1")

    train = _window(raw["train"], length, minimum, "train")
    windows = raw["holdouts"]
    if not isinstance(windows, list) or not 2 <= len(windows) <= MAX_HOLDOUTS:
        raise InvalidInput(f"declare between two and {MAX_HOLDOUTS} holdouts")
    holdouts = [_window(item, length, minimum, "holdout") for item in windows]
    for previous, following in zip([train, *holdouts[:-1]], holdouts, strict=True):
        if previous[1] > following[0]:
            raise InvalidInput("training and holdouts must be chronologically ordered and disjoint")
    if aligned:
        for start, end in [train, *holdouts]:
            if not contribution_schedule(end - start, lab_spec, start):
                raise InvalidInput(f"window [{start}, {end}) has no aligned contribution with a complete cycle")
    evidence = None
    if version == 2:
        policy = _mapping(raw["evidence"], {"seed", "min_holdouts", "min_total_holdout_bars"}, "evidence")
        seed = lab_bootstrap.config(policy["seed"])["seed"]
        count, total = policy["min_holdouts"], policy["min_total_holdout_bars"]
        if type(count) is not int or not 2 <= count <= MAX_HOLDOUTS:
            raise InvalidInput("evidence min_holdouts is outside the supported range")
        if type(total) is not int or not 2 * lab_bootstrap.MIN_BARS <= total <= length:
            raise InvalidInput("evidence min_total_holdout_bars is outside the supported range")
        if len(holdouts) < count or sum(end - start for start, end in holdouts) < total:
            raise InvalidInput("holdouts do not meet the declared evidence coverage")
        if any(end - start < lab_bootstrap.MIN_BARS for start, end in holdouts):
            raise InvalidInput("evidence requires at least 64 bars in every holdout")
        evidence = Evidence(seed, count, total)
    return GatePlan(lab_spec, train, holdouts, advantage, improvement, shortfall, evidence)


def select_challenger(scores: dict) -> str:
    """Rank the fixed challenger set using the frozen training tie-break."""
    return min(("rule", "agent"), key=lambda name: (
        -Decimal(scores[name]["twr"]), Decimal(scores[name]["max_drawdown"]), name != "rule",
    ))


def classify_holdout(gain: Decimal, reduction: Decimal, plan: GatePlan) -> tuple[bool, str]:
    if gain >= plan.advantage:
        return True, "return_advantage"
    if reduction >= plan.improvement and gain >= -plan.shortfall:
        return True, "drawdown_reduction_with_bounded_shortfall"
    if reduction >= plan.improvement:
        return False, "excess_return_shortfall"
    return False, "neither_threshold_met"


def classify_with_sensitivity(gain: Decimal, reduction: Decimal, plan: GatePlan,
                              sensitivity: dict | None = None) -> tuple[bool, str]:
    """Screen using validated bootstrap data; upper endpoints do not affect the verdict."""
    passed, reason = classify_holdout(gain, reduction, plan)
    if not passed or plan.evidence is None:
        return passed, reason
    if sensitivity is None or sensitivity["status"] != "available":
        return False, "sensitivity_unavailable"
    # Both the point estimate and the lower percentiles must pass the same
    # route. These descriptive ranges are not calibrated confidence bounds.
    gain_low = min(gain, Decimal(sensitivity["return_advantage"][0]))
    reduction_low = min(reduction, Decimal(sensitivity["drawdown_reduction"][0]))
    if gain_low >= plan.advantage:
        return True, "return_advantage"
    if reduction_low >= plan.improvement and gain_low >= -plan.shortfall:
        return True, "drawdown_reduction_with_bounded_shortfall"
    return False, "sensitivity_threshold_not_met"


def _evaluate(
    bars: list[Bar], data_sha: str, spec: object, comparator: Callable | None, schema_version: int,
    bootstrap: dict | None = None,
) -> dict:
    validate_bars(bars, data_sha)
    plan = validate_gate_plan(spec, len(bars), aligned=schema_version >= 2)
    if (schema_version == EVIDENCE_SCHEMA_VERSION) != (plan.evidence is not None):
        raise InvalidInput("gate report schema does not match the gate plan")
    if plan.evidence is not None:
        bootstrap = lab_bootstrap.config(plan.evidence.seed)
    lab_spec, train, holdouts = plan.lab_spec, plan.train, plan.holdouts
    if comparator is None:
        comparator = compare

    with localcontext() as ctx:
        ctx.prec = 200
        train_sha, scores, _ = _compute(bars, train, lab_spec, comparator, schema_version)
        # Training ranks only the challengers. DCA-relative pass criteria are
        # applied out of sample; exact ties favor the deterministic rule.
        selected = select_challenger(scores)
        results = []
        for bounds in holdouts:
            win_sha, win_scores, participants = _compute(bars, bounds, lab_spec, comparator, schema_version)
            baseline, challenger = win_scores["dca"], win_scores[selected]
            gain = Decimal(challenger["twr"]) - Decimal(baseline["twr"])
            reduction = Decimal(baseline["max_drawdown"]) - Decimal(challenger["max_drawdown"])
            row = {
                "window": list(bounds),
                "dataset_sha256": win_sha,
                "baseline": baseline,
                "challenger": challenger,
                "return_advantage": decimal_text(gain),
                "drawdown_reduction": decimal_text(reduction),
            }
            if bootstrap is not None:
                start, end = bounds
                span = bars[start + 1].timestamp - bars[start].timestamp
                regular = all(bars[i].timestamp - bars[i - 1].timestamp == span for i in range(start + 2, end))
                row["bootstrap"] = lab_bootstrap.sample(participants, selected, end - start,
                                                        bootstrap["seed"], win_sha, regular=regular)
            row["passed"], row["reason"] = classify_with_sensitivity(gain, reduction, plan, row.get("bootstrap"))
            results.append(row)
    return {
        "schema_version": schema_version,
        "kind": GATE_KIND if schema_version >= 2 else LEGACY_GATE_KIND,
        "dataset_sha256": data_sha,
        "spec": spec,
        "selected": selected,
        "verdict": "review" if all(item["passed"] for item in results) else "reject",
        "train": {"window": list(train), "dataset_sha256": train_sha, "scores": scores},
        "holdouts": results,
        **({"uncovered_ranges": uncovered_ranges([train, *holdouts], len(bars))} if schema_version >= 2 else {}),
        **({"bootstrap": bootstrap} if bootstrap is not None else {}),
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
    if not isinstance(saved, dict):
        raise InvalidInput("not an Agent Lab gate report")
    if saved.get("dataset_sha256") != data_sha:
        raise InvalidInput("gate report dataset mismatch")
    version = saved.get("schema_version")
    if type(version) is not int or version not in SUPPORTED_GATE_VERSIONS:
        raise InvalidInput("unsupported Agent Lab gate schema version")
    expected_kind = LEGACY_GATE_KIND if version == 1 else GATE_KIND
    if saved.get("kind") != expected_kind:
        raise InvalidInput("not an Agent Lab gate report")
    config = None
    if version == BOOTSTRAP_SCHEMA_VERSION:
        config = lab_bootstrap.validate_config(saved.get("bootstrap"))
    rebuilt = encode(_evaluate(bars, data_sha, saved.get("spec"), comparator, version, config))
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
    commands.choices["run"].add_argument(
        "--bootstrap-seed", type=int, help="opt in to report-only paired block resampling (schema v3)",
    )
    args = parser.parse_args()
    try:
        bars, digest = read_bars(args.bars, max_bytes=MAX_INPUT_BYTES)
        if args.command == "run":
            spec = load_json(read_input(args.spec, max_bytes=MAX_INPUT_BYTES).decode("utf-8"))
            out = encode(evaluate(bars, digest, spec, bootstrap_seed=args.bootstrap_seed))
        else:
            out = verify(bars, digest, read_input(args.report, max_bytes=MAX_INPUT_BYTES))
        sys.stdout.buffer.write(out)
    except (OSError, ValueError, csv.Error, ArithmeticError, RecursionError) as error:
        parser.exit(2, f"lab gate: {error}\n")


if __name__ == "__main__":
    main()
