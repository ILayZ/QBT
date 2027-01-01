"""Freeze and verify the offline hourly BTC/USD benchmark before scoring."""

import argparse
from datetime import timedelta
from pathlib import Path

from .lab import validate_spec
from .lab_prereg import canonical, digest, file_digest, hex_digest, timestamp
from .paper import MAX_BARS, load_json

VERSION = "qbt-lab-rl-v1"
VALUATION_VERSION = "qbt-lab-rl-v2"
CLOCK = {"bar_seconds": 3600, "apply_lag": 1, "fill_lag_after_application": 1, "first": "defer"}
SEARCH = {
    "algorithms": ["finrl-ppo", "finrl-a2c", "sb3-dqn"],
    "selection": "max-validation-btc-per-usd-mean-over-seeds-then-earliest-checkpoint",
    "features": ["return-1h", "return-24h", "volatility-24h", "candle-return", "schedule"],
    "failed_trial": "record-and-invalidate-family",
}
ANALYSIS = {
    "primary": "historical-paired-btc-per-contributed-usd-vs-dca-after-execution-costs",
    "exploratory": ["native-dip", "lagged-always-buy", "matched-llm"],
    "diagnostics": ["residual-usd", "terminal-usd", "twr", "drawdown", "exposure", "forced", "inference-usd"],
    "missing_slot": "invalidate-affected-panel",
    "insufficient": "inconclusive",
    "minimum_relative_bps": 5,
    "minimum_complete_blocks": 20,
    "block_days": 7,
    "method": "paired-nonoverlapping-block-bootstrap-bonferroni-three-two-sided",
    "family_alpha": "0.05",
    "resamples": 20000,
    "bootstrap_seed": 444,
}


def fields(obj: object, names: set[str]) -> None:
    if not isinstance(obj, dict) or set(obj) != names:
        raise ValueError(f"expected exactly {sorted(names)}")


def validate_folds(folds: list) -> None:
    if not isinstance(folds, list) or not folds:
        raise ValueError("at least one fold required")
    previous_end = None
    for fold in folds:
        keys = ("train_start", "validation_start", "test_start", "test_end")
        fields(fold, set(keys))
        boundaries = [timestamp(fold[key]) for key in keys]
        if any(t.minute or t.second for t in boundaries):
            raise ValueError("use UTC hour boundaries")
        if any(b - a < timedelta(hours=4) for a, b in zip(boundaries[:-1], boundaries[1:], strict=True)):
            raise ValueError("each chronological slice must admit a full contribution")
        if previous_end and boundaries[2] < previous_end:
            raise ValueError("test slices must be ordered and disjoint")
        if boundaries[3] - boundaries[2] > timedelta(hours=MAX_BARS):
            raise ValueError("test slice exceeds comparator capacity")
        previous_end = boundaries[3]


def protocol_digest(spec: dict) -> str:
    names = {"version", "bars_sha256", "folds", "lab", "clock", "search", "analysis"}
    if isinstance(spec, dict) and spec.get("version") == VALUATION_VERSION:
        names.add("valuation_only_sha256")
        if not hex_digest(spec.get("valuation_only_sha256")):
            raise ValueError("invalid valuation-only fingerprint")
    fields(spec, names)
    if spec["version"] not in (VERSION, VALUATION_VERSION) or not hex_digest(spec["bars_sha256"]):
        raise ValueError("invalid version or bars fingerprint")
    validate_folds(spec["folds"])
    lab = spec["lab"]
    if not isinstance(lab, dict) or "agent_actions" in lab:
        raise ValueError("expected pre-decision lab settings")
    validate_spec({**lab, "agent_actions": ["defer"] * 4}, 4)
    if (lab["symbol"], lab["every_bars"], lab["max_deferral_bars"]) != ("BTC/USD", 24, 2):
        raise ValueError("expected BTC/USD with daily deposits and two-hour deadline")
    if canonical(spec["clock"]) != canonical(CLOCK) or canonical(spec["analysis"]) != canonical(ANALYSIS):
        raise ValueError("clock or analysis differs from v1")
    search = spec["search"]
    fields(search, set(SEARCH) | {"seeds", "trials_per_algorithm_per_fold", "steps_per_trial"})
    if canonical({k: search[k] for k in SEARCH}) != canonical(SEARCH):
        raise ValueError("unsupported search plan")
    seeds = search["seeds"]
    if (
        not isinstance(seeds, list) or len(seeds) < 5
        or any(type(s) is not int or not 0 <= s < 2**32 for s in seeds)
        or len(set(seeds)) != len(seeds)
    ):
        raise ValueError("expected at least five distinct uint32 seeds")
    trials = search["trials_per_algorithm_per_fold"]
    steps = search["steps_per_trial"]
    if type(trials) is not int or trials != len(seeds) or type(steps) is not int or steps < 1:
        raise ValueError("expected one bounded trial per seed")
    return digest(canonical(spec))


def verify(spec: dict, expected: str, bars: Path) -> None:
    if protocol_digest(spec) != expected:
        raise ValueError("protocol digest mismatch")
    if file_digest(bars) != spec["bars_sha256"]:
        raise ValueError("bars digest mismatch")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("spec", type=Path)
    parser.add_argument("--bars", type=Path, required=True)
    phase = parser.add_mutually_exclusive_group(required=True)
    phase.add_argument("--freeze", action="store_true")
    phase.add_argument("--verify", metavar="EXPECTED_SHA256")
    args = parser.parse_args()
    try:
        spec = load_json(args.spec.read_text(encoding="utf-8"))
        expected = protocol_digest(spec) if args.freeze else args.verify
        verify(spec, expected, args.bars)
    except (OSError, ValueError, RecursionError) as exc:
        parser.error(str(exc))
    print(expected)


if __name__ == "__main__":
    main()
