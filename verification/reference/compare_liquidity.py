"""Offline black-box FIFO and liquidity comparison with reproducible case IDs."""

import argparse
import itertools
import json
import random
from dataclasses import replace
from decimal import Decimal as D
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory

from compare_cli import check_trace, compare_number, invoke, write_bars
from liquidity import Candle, Policy, simulate
from reproduce import UnlocalizedDivergence, cli_identity, run_checked

NAME = "LiquidityProbe"
POLICIES = [Policy(0)] + [Policy(v, retries) for v in (1, 2, 3) for retries in (0, 2)]
DIRECTIONS = list(itertools.product((-1, 0, 1), repeat=3))


def rule():
    def condition(op):
        return {"op": op, "left": {"op": "field", "field": "close"}, "right": {"op": "field", "field": "open"}}
    return {"schema": "qbt.rule/1", "revision": 1, "name": NAME, "position": "accumulate",
            "entry": {"when": condition("gt"), "amount": 16}, "exit": {"when": condition("lt")}}


def fixture(case):
    first_boundary = len(DIRECTIONS) * len(POLICIES)
    if first_boundary <= case < first_boundary + 4:
        minimum, fill_minimum = tuple(itertools.product((16, 24), (False, True)))[case - first_boundary]
        opening = 1704146400
        return Policy(3, minimum=D(minimum), fill_minimum=fill_minimum), [
            Candle(opening, D(8), D(9), D(8)),
            Candle(opening + 3600, D(8), D(8), D(8)),
        ]
    policy = POLICIES[case % len(POLICIES)]
    shape = case // len(POLICIES)
    if shape < len(DIRECTIONS):
        # Exhaust the signal triples after an initial buy. Include one thin and one dry open.
        directions = (1, *DIRECTIONS[shape], 0)
        prices, volumes = [8, 8, 16, 8, 4], [2, 0, 2, 8, 2]
    else:
        rng = random.Random(case)
        directions = rng.choices((-1, 0, 1), k=24)
        prices = rng.choices((4, 8, 16, 32), k=24)
        volumes = rng.choices((0, 1, 2, 4, 16), k=24)
    bars = [Candle(1704146400 + index * 3600, D(price), D(price + sign), D(volume))
            for index, (price, sign, volume) in enumerate(zip(prices, directions, volumes, strict=True))]
    if shape >= len(DIRECTIONS) and policy.version:
        policy = replace(policy, minimum=D(rng.choice((2, 4, 8, 12, 16, 24))), fill_minimum=rng.choice((False, True)))
    return policy, bars


def check_case(cli, work, policy, bars):
    write_bars(work, bars)
    (work / "rule.json").write_text(json.dumps(rule()))
    args = [cli, "run", "--input", "bars.csv", "--ledger", "orders.csv", "--equity", "equity.json",
            "--summary", "summary.json", "--strategy", "@rule.json", "--capital", "256", "--fee", ".125",
            "--slippage", "0", "--execution", json.dumps(policy.as_json())]
    if policy.minimum:
        args.extend(["--min-notional", str(policy.minimum)])
    invoke(args, work)
    states, events, pnl = simulate(bars, policy)
    check_trace(NAME, states, events, work)
    [summary] = json.loads((work / "summary.json").read_text(), parse_float=D)["portfolios"]
    if summary["completed_trades"] != len(pnl):
        raise UnlocalizedDivergence(f"FIFO trade count: expected {len(pnl)}, got {summary['completed_trades']}")
    gains = sum((x for x in pnl if x > 0), D(0))
    losses = -sum((x for x in pnl if x < 0), D(0))
    factor = gains / losses if losses else ("infinite" if gains else None)
    rate = D(sum(x > 0 for x in pnl)) / len(pnl) if pnl else None
    for field, expected in (("win_rate", rate), ("profit_factor", factor)):
        actual = summary[field]
        if isinstance(expected, D):
            compare_number(field, actual, expected)
        elif actual != expected:
            raise AssertionError(f"{field}: expected {expected}, got {actual}")


def run(cli, start, count, failure_dir):
    binary = cli_identity(cli)
    with TemporaryDirectory() as tmp:
        work = Path(tmp)
        for case in range(start, start + count):
            policy, bars = fixture(case)
            check = partial(check_case, cli, work, policy)
            run_checked(check, bars, work, f"liquidity case {case} {policy.as_json()}", failure_dir, binary=binary)
    print(f"Matched {count} FIFO/liquidity cases starting at {start}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cli", type=Path)
    parser.add_argument("--case", type=int, default=0)
    parser.add_argument("--cases", type=int, default=256)
    parser.add_argument("--failure-dir", type=Path, default=Path("reference-failures"))
    args = parser.parse_args()
    if args.case < 0 or args.cases < 1:
        parser.error("case must be nonnegative and cases must be positive")
    run(args.cli.resolve(), args.case, args.cases, args.failure_dir)
