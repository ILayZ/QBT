"""Compare internal engine state at each hourly close with the independent Decimal oracles."""

import argparse
import json
import os
import shutil
import subprocess
from collections import Counter
from dataclasses import asdict
from datetime import datetime
from decimal import Decimal as D
from itertools import chain, pairwise
from pathlib import Path
from tempfile import TemporaryDirectory, mkdtemp

import compare_cli
import compare_liquidity
from liquidity import simulate
from next_open import interpret

ROOT = Path(__file__).resolve().parents[2]
TEST = "backtest::simulation::reference_trace::export_engine_reference_states"
NUMERIC = {"cash", "position", "equity", "realized", "unrealized", "reserve", "remaining", "price", "fee", "quantity"}
SUPPORTED_STRATEGIES = {"DCA", "DipDCA", "Rule"}
TRACE_ROW_KEYS = {"timestamp", "cash", "position", "equity", "realized", "unrealized", "reserve",
                  "pending", "events", "signal"}
EVENT_KEYS = {"signal_time", "execution_time", "side", "status", "cash", "price", "quantity", "fee"}
PENDING_KEYS = {"side", "time", "remaining", "retries"}


def is_finite_number(value):
    return type(value) is int or (type(value) is D and value.is_finite())


def oracle_support(case):
    """Return an unsupported reason if the independent oracles do not cover this case, else None."""
    strategy = case.get("strategy")
    if not isinstance(strategy, dict) or len(strategy) != 1:
        return "unmodeled_strategy"
    [name] = strategy
    if name not in SUPPORTED_STRATEGIES:
        return "unmodeled_strategy"
    config = case.get("config") or {}
    if config.get("timeframe", "1h") != "1h":
        return "non_hourly_bars"
    bars = case.get("bars") or []
    stamps = [int(datetime.fromisoformat(bar["timestamp"]).timestamp()) for bar in bars]
    if any(curr - prev != 3600 for prev, curr in pairwise(stamps)):
        return "non_hourly_bars"
    if config.get("cash_flows"):
        return "external_cash_flows"
    budget = case.get("budget") or {}
    if name in {"DCA", "DipDCA"} and budget.get("daily_limit") is None:
        return "unbounded_daily_allowance"
    return None


def scenario(family, seed):
    if family == "liquidity":
        policy, bars = compare_liquidity.fixture(seed)
        capital, fee, slippage = 256, D(".125"), 0
        strategy = {"Rule": compare_liquidity.rule()}
        execution = policy.as_json()
        budget = {"include_fees": False, "min_notional": policy.minimum or None}
        states, events, _ = simulate(bars, policy)
        ledger = {}
        for event in events:
            ledger.setdefault(event["execution_time"], []).append(event)
        rows = [dict(row, events=ledger.get(row["timestamp"], []), reserve=0,
                     pending=asdict(row["pending"]) if row["pending"] else None) for row in states]
    elif family == "next_open":
        plan, bars = compare_cli.fixture(seed)
        capital, fee, slippage = plan.capital, plan.fee, plan.slippage
        dip = plan.strategy == "DipDCA"
        params = (dict(daily_allocation=plan.amount, lookback_hours=plan.lookback, drop_fraction=plan.drop)
                  if dip else dict(interval_hours=plan.interval, amount=plan.amount))
        strategy, execution = {plan.strategy: params}, {"model": "next_open"}
        budget = dict(include_fees=plan.include_fees, daily_limit=plan.limit, min_notional=plan.minimum)
        rows = []
        for state in interpret(plan, bars)["bars"]:
            rows.append(dict(timestamp=state["timestamp"], cash=state["cash"], position=state["position"],
                             equity=state["equity"], reserve=state["reserve"], realized=0,
                             unrealized=state["equity"] - capital, pending=None,
                             signal="buy" if state["pending"] is not None else None,
                             events=[state["order"]] if state["order"] else []))
    else:
        raise ValueError(f"unsupported family {family}")
    inputs = [dict(timestamp=compare_cli.stamp(b.timestamp), open=b.open, close=b.close,
                   low=min(b.open, b.close), high=max(b.open, b.close), volume=getattr(b, "volume", 100)) for b in bars]
    key = f"{family}-{seed}"
    case = dict(version=1, id=key, bars=inputs, strategy=strategy, budget=budget,
                config=dict(initial_capital=capital, trading_fee=fee, slippage=slippage, risk_free_rate=0,
                            execution=execution))
    return case, dict(version=1, id=key, bars=rows)


def compare(expected, actual, path="", field=None):
    if field in NUMERIC:
        if type(actual) not in (int, D):
            raise AssertionError(f"{path}: expected finite number, got {actual!r}")
        compare_cli.compare_number(path, actual, D(expected))
    elif isinstance(expected, dict):
        if not isinstance(actual, dict) or expected.keys() != actual.keys():
            raise AssertionError(f"{path}: fields differ")
        for key, value in expected.items():
            compare(value, actual[key], f"{path}.{key}", key)
    elif isinstance(expected, list):
        if not isinstance(actual, list) or len(expected) != len(actual):
            raise AssertionError(f"{path}: expected {len(expected)} items, got {actual!r}")
        for i, value in enumerate(expected):
            compare(value, actual[i], f"{path}[{i}]")
    elif type(actual) is not type(expected) or actual != expected:
        raise AssertionError(f"{path}: expected {expected!r}, got {actual!r}")


def encode(obj):
    # All generated input parameters are exactly representable. Expected accounting
    # numbers on disk retain Decimal's full precision as strings.
    return json.dumps(obj, default=float, allow_nan=False, separators=(",", ":"))


def execute(work, cases, release):
    source, output = work / "inputs.jsonl", work / "outputs.jsonl"
    with source.open("w") as stream:
        for case in cases:
            print(encode(case), file=stream)
    output.unlink(missing_ok=True)
    subprocess.run(["cargo", "test", "--offline", "--locked", *(["--release"] if release else []),
                    "-p", "qbt-engine", "--lib", TEST, "--", "--ignored", "--exact"], cwd=ROOT, check=True,
                   env=dict(os.environ, QBT_REFERENCE_INPUT=str(source), QBT_REFERENCE_OUTPUT=str(output)))
    return output


def generated(args):
    # Frozen minimized regression survives future changes to the random generator.
    regression = Path(__file__).with_name("fifo_state_regression.json")
    saved = json.loads(regression.read_text(), parse_float=D)
    yield saved["input"], saved["expected"]
    for family, count in (("next_open", args.next_open), ("liquidity", args.liquidity)):
        for seed in range(args.seed, args.seed + count):
            yield scenario(family, seed)


def unsupported_cases():
    """Valid engine inputs with no independent reference for these features."""
    base, _ = scenario("next_open", 0)
    _, bars = compare_cli.fixture(0)
    first = bars[0].timestamp
    return (
        dict(base, id="unsupported-unbounded-daily-allowance",
             budget=dict(base["budget"], daily_limit=None)),
        dict(base, id="unsupported-quarter-hour-bars",
             config=dict(base["config"], timeframe="15m"),
             bars=[dict(bar, timestamp=compare_cli.stamp(first + index * 900))
                   for index, bar in enumerate(base["bars"])]),
        dict(base, id="unsupported-momentum-sma",
             strategy={"MomentumSMA": {"lookback": 2, "buy_threshold": 0.125, "sell_threshold": 0.125}}),
        dict(base, id="unsupported-external-cash-flows",
             config=dict(base["config"], cash_flows=[{"timestamp": base["bars"][1]["timestamp"], "amount": 16}])),
    )


def replay_detail(case, expected, index, error, dest, release):
    prefix = dict(case, bars=case["bars"][:index + 1])
    try:
        replay = json.loads(execute(dest.resolve(), [prefix], release).read_text(), parse_float=D)
        compare(expected["id"], replay["id"], "id")
        compare(expected["version"], replay["version"], "version")
        if "error" in replay:
            return f"prefix replay failed: {replay['error']}"
        if len(replay["bars"]) != index + 1:
            return "prefix replay failed: unexpected trace length"
        for i, observed in enumerate(replay["bars"]):
            compare(expected["bars"][i], observed, f"bar[{i}]")
    except AssertionError as repeated:
        if str(repeated) == str(error):
            return f"reproduced on first divergent prefix ({index + 1} bars)"
        return f"prefix produced a different mismatch: {repeated}"
    except (OSError, ValueError, KeyError, TypeError, IndexError, subprocess.SubprocessError) as exc:
        return f"prefix replay failed: {type(exc).__name__}: {exc}"
    return "prefix matched; full-run divergence was not reproduced (possible future-bar dependence)"


def verify_case(case, expected, actual, args):
    index = None
    try:
        if isinstance(actual, dict) and actual.get("id") == case["id"] and "error" in actual:
            raise AssertionError(f"engine failed: {actual['error']}")
        if not isinstance(actual, dict) or actual.keys() != expected.keys():
            raise AssertionError("invalid versioned trace envelope")
        compare(expected["id"], actual["id"], "id")
        compare(expected["version"], actual["version"], "version")
        if len(actual["bars"]) != len(expected["bars"]):
            raise AssertionError("trace length mismatch")
        for index, row in enumerate(expected["bars"]):
            compare(row, actual["bars"][index], f"bar[{index}]")
    except (AssertionError, KeyError, TypeError) as error:
        fail_case(case, expected, actual, args, error, index)


def fail_case(case, expected, actual, args, error, index=None):
    args.failure_dir.mkdir(parents=True, exist_ok=True)
    dest = Path(mkdtemp(prefix=case["id"] + "-", dir=args.failure_dir))
    (dest / "original.jsonl").write_text(encode(case) + "\n")
    (dest / "expected.json").write_text(json.dumps(expected, default=str))
    (dest / "observed.json").write_text(json.dumps(actual, default=str))
    detail = f"{case['id']} {case['config']['execution']}: {error}; evidence {dest}"
    if index is not None:
        detail += "; " + replay_detail(case, expected, index, error, dest, args.release)
    (dest / "diagnostic.txt").write_text(detail + "\n")
    raise AssertionError(detail) from error


def read_trace(stream):
    line = stream.readline()
    try:
        return json.loads(line, parse_float=D) if line else None
    except ValueError:
        return line  # Retain malformed output in the failure bundle.


def verify_unsupported(case, reason, actual, args):
    # Probes still have to be accepted by the real engine; only oracle parity
    # is unavailable. Invalid input or a broken exporter must not count here.
    expected = {"oracle": "unsupported", "reason": reason}
    try:
        if isinstance(actual, dict) and actual.get("id") == case["id"] and "error" in actual:
            raise AssertionError(f"engine rejected out-of-domain probe: {actual['error']}")
        if not isinstance(actual, dict) or actual.keys() != {"version", "id", "bars"}:
            raise AssertionError("invalid versioned trace envelope for out-of-domain probe")
        compare(case["id"], actual["id"], "id")
        compare(case["version"], actual["version"], "version")
        if not isinstance(actual["bars"], list) or len(actual["bars"]) != len(case["bars"]):
            raise AssertionError("trace length mismatch for out-of-domain probe")
        for index, (bar, row) in enumerate(zip(case["bars"], actual["bars"], strict=True)):
            if not isinstance(row, dict):
                raise AssertionError(f"bar[{index}]: missing trace row for out-of-domain probe")
            if row.keys() != TRACE_ROW_KEYS:
                raise AssertionError(f"bar[{index}]: trace row fields differ for out-of-domain probe")
            timestamp = int(datetime.fromisoformat(bar["timestamp"]).timestamp())
            compare(timestamp, row.get("timestamp"), f"bar[{index}].timestamp")
            for key in row.keys() & NUMERIC:
                if not is_finite_number(row[key]):
                    raise AssertionError(f"bar[{index}].{key}: expected finite number, got {row[key]!r}")
            if not isinstance(row["events"], list):
                raise AssertionError(f"bar[{index}].events: expected list, got {row['events']!r}")
            for event_index, event in enumerate(row["events"]):
                if not isinstance(event, dict) or event.keys() != EVENT_KEYS:
                    raise AssertionError(f"bar[{index}].events[{event_index}]: invalid event fields")
                for key in EVENT_KEYS & NUMERIC:
                    if not is_finite_number(event[key]):
                        raise AssertionError(
                            f"bar[{index}].events[{event_index}].{key}: expected finite number, got {event[key]!r}")
            pending = row["pending"]
            if pending is not None:
                if not isinstance(pending, dict) or pending.keys() != PENDING_KEYS:
                    raise AssertionError(f"bar[{index}].pending: invalid pending fields")
                if not is_finite_number(pending["remaining"]):
                    raise AssertionError(
                        f"bar[{index}].pending.remaining: expected finite number, got {pending['remaining']!r}")
    except AssertionError as error:
        fail_case(case, expected, actual, args, error)


def classified_supported(args):
    for case, expected in generated(args):
        reason = oracle_support(case)
        if reason is not None:
            raise AssertionError(f"generated case {case['id']} is unsupported by oracle: {reason}")
        yield case, expected


def classified_probes():
    probes = []
    for case in unsupported_cases():
        reason = oracle_support(case)
        if reason is None:
            raise AssertionError(f"probe {case['id']} is covered by the oracle")
        probes.append((reason, case))
    return probes


def run(args):
    with TemporaryDirectory() as tmp:
        work = Path(tmp)
        try:
            probes = classified_probes()
            cases = chain((case for case, _ in classified_supported(args)), (case for _, case in probes))
            output = execute(work, cases, args.release)
        except (OSError, subprocess.SubprocessError) as exc:
            args.failure_dir.mkdir(parents=True, exist_ok=True)
            dest = Path(mkdtemp(prefix="exporter-", dir=args.failure_dir))
            shutil.copytree(work, dest, dirs_exist_ok=True)
            (dest / "diagnostic.txt").write_text(str(exc) + "\n")
            raise RuntimeError(f"state exporter failed; batch evidence {dest}") from exc
        compared = 0
        unsupported = Counter()
        with output.open() as stream:
            for case, expected in classified_supported(args):
                verify_case(case, expected, read_trace(stream), args)
                compared += 1
            for reason, case in probes:
                verify_unsupported(case, reason, read_trace(stream), args)
                unsupported[reason] += 1
            if stream.readline():
                raise AssertionError("exporter emitted unexpected trailing case")
        breakdown = ", ".join(f"{reason}={count}" for reason, count in sorted(unsupported.items()))
        print(f"State parity v1: {compared} cases matched "
              f"(1 frozen, {args.next_open} next-open, {args.liquidity} liquidity); "
              f"{sum(unsupported.values())} unsupported by the oracle ({breakdown}), not compared")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--release", action="store_true")
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--next-open", type=int, default=1000)
    parser.add_argument("--liquidity", type=int, default=256)
    parser.add_argument("--failure-dir", type=Path, default=Path("reference-failures"))
    args = parser.parse_args()
    if min(args.seed, args.next_open, args.liquidity) < 0 or args.next_open + args.liquidity == 0:
        parser.error("require nonnegative seed and counts, with at least one case")
    run(args)
