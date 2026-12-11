"""Compare the public qbt run outputs to the independent next-open interpreter."""

import argparse
import csv
import json
import random
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from next_open import D, Bar, Plan, interpret


LEDGER_FIELDS = ["strategy", "signal_time", "execution_time", "side", "status", "price", "quantity", "fee", "cash"]


def stamp(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat()


def compare_number(field, actual, expected):
    value = D(actual)
    # Absolute floor near zero, relative tolerance for larger account values.
    if not value.is_finite() or abs(value - expected) > max(D("1e-12"), abs(expected) * D("1e-12")):
        raise AssertionError(f"{field}: expected {expected}, got {value}")


def check_outputs(plan, trace, work):
    with (work / "orders.csv").open() as stream:
        reader = csv.DictReader(stream)
        if reader.fieldnames != LEDGER_FIELDS:
            raise AssertionError(f"unexpected order ledger header {reader.fieldnames}")
        orders = list(reader)
    equities = json.loads((work / "equity.json").read_text(), parse_float=D)
    if type(equities.get("version")) is not int or equities["version"] != 1:
        raise AssertionError(f"unsupported equity version {equities.get('version')!r}")
    [curve] = equities["portfolios"]
    if curve["name"] != plan.strategy:
        raise AssertionError(f"unexpected equity portfolio {curve['name']}")
    events = [row["order"] for row in trace if row["order"] is not None]
    for event, actual in zip(events, orders, strict=True):
        if None in actual or None in actual.values():
            raise AssertionError(f"wrong ledger field count at {event['execution_time']}")
        for key in ("signal_time", "execution_time", "side", "status"):
            expected = stamp(event[key]) if key.endswith("_time") else event[key]
            if actual[key] != expected:
                raise AssertionError(f"{key} at {event['execution_time']}: expected {expected}, got {actual[key]}")
        if actual["strategy"] != plan.strategy:
            raise AssertionError(f"unexpected ledger strategy {actual['strategy']}")
        for key in ("price", "quantity", "fee", "cash"):
            compare_number(f"{key} at {event['execution_time']}", actual[key], event[key])
    for row, ts, value in zip(trace, equities["timestamps"], curve["values"], strict=True):
        expected = stamp(row["timestamp"])
        if ts not in (expected, expected.replace("+00:00", "Z")):
            raise AssertionError(f"unexpected equity timestamp {ts}")
        if type(value) not in (int, D):
            raise AssertionError(f"expected a JSON number for equity at {ts}, got {value!r}")
        compare_number(f"equity at {ts}", value, row["equity"])


def run_case(cli, seed, work):
    rng = random.Random(seed)
    plan = Plan(strategy=("DCA", "DipDCA")[seed % 2], capital=D(rng.choice([15, 50, 200])),
                amount=D(rng.choice([4, 10, 20])), fee=D(rng.choice(["0", ".25"])),
                slippage=D(rng.choice(["0", ".125"])), minimum=D(rng.choice([1, 5])),
                limit=D(rng.choice([5, 15, 25])), include_fees=rng.choice([True, False]),
                interval=rng.randint(1, 3), lookback=rng.randint(2, 6),
                drop=D(rng.choice([".0625", ".125", ".25", ".5"])))
    bars = [Bar(1704146400 + hour * 3600, D(rng.randint(5, 20)), D(rng.randint(5, 20)))
            for hour in range(rng.randint(8, 24))]
    with (work / "bars.csv").open("w", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(("timestamp", "open", "high", "low", "close", "volume"))
        for bar in bars:
            writer.writerow((stamp(bar.timestamp), bar.open, max(bar.open, bar.close),
                             min(bar.open, bar.close), bar.close, 100))
    args = [cli, "run", "--input", "bars.csv", "--ledger", "orders.csv", "--equity", "equity.json",
            "--strategy", plan.strategy, "--capital", str(plan.capital), "--order-amount", str(plan.amount),
            "--daily-limit", str(plan.limit), "--fee", str(plan.fee), "--slippage", str(plan.slippage),
            "--min-notional", str(plan.minimum), "--dca-interval", str(plan.interval),
            "--dip-percent", str(plan.drop * 100), "--dip-lookback", str(plan.lookback)]
    if plan.include_fees:
        args.append("--limit-includes-fees")
    # Require each invocation to produce both artifacts, even in a reused workspace.
    for name in ("orders.csv", "equity.json"):
        (work / name).unlink(missing_ok=True)
    result = subprocess.run(args, cwd=work, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                            text=True, timeout=30)
    if result.returncode:
        raise RuntimeError(f"qbt exited with {result.returncode}: {result.stderr}")
    check_outputs(plan, interpret(plan, bars)["bars"], work)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cli", type=Path)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--cases", type=int, default=1000)
    args = parser.parse_args()
    if args.cases < 1:
        parser.error("--cases must be positive")
    with TemporaryDirectory() as tmp:
        for seed in range(args.seed, args.seed + args.cases):
            try:
                run_case(args.cli.resolve(), seed, Path(tmp))
            except Exception as exc:
                raise RuntimeError(f"next_open v1: reproduce with --seed {seed} --cases 1") from exc
    print(f"Matched {args.cases} next-open traces starting at seed {args.seed}")
