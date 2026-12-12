"""Cross-run relations for next-open outputs observed through the production CLI."""

import csv
import json
import sys
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

from compare_cli import check_case, compare_number, fixture, stamp
from next_open import D


def observed(work):
    with (work / "orders.csv").open() as stream:
        orders = list(csv.DictReader(stream))
    report = json.loads((work / "equity.json").read_text(), parse_float=D)
    return orders, report["portfolios"][0]["values"]


def check_relations(cli, work):
    for seed in (2, 17):  # DCA and DipDCA
        plan, bars = fixture(seed)
        # Keep cash funded and the order floor well below the order amount.
        plan = replace(plan, fee=D(0), slippage=D(0), capital=D(256), amount=D(16),
                       minimum=D(1), limit=D(64), drop=D(".125"), lookback=2)
        check_case(cli, plan, bars, work)
        orders, equity = observed(work)
        if not any(row["status"] == "filled" for row in orders):
            raise AssertionError(f"relation case {seed} needs a fill")
        original = [(work / name).read_bytes() for name in ("orders.csv", "equity.json")]
        check_case(cli, plan, bars, work)
        if original != [(work / name).read_bytes() for name in ("orders.csv", "equity.json")]:
            raise AssertionError(f"non-deterministic public output, seed {seed}")

        cut = len(bars) // 2
        changes = [replace(bar, open=bar.open * 4, close=bar.close * 2) for bar in bars[cut:]]
        check_case(cli, plan, bars[:cut] + changes, work)
        altered_orders, altered_equity = observed(work)
        cutoff = stamp(bars[cut].timestamp)
        if ([o for o in orders if o["execution_time"] < cutoff] !=
                [o for o in altered_orders if o["execution_time"] < cutoff] or equity[:cut] != altered_equity[:cut]):
            raise AssertionError(f"future suffix changed prefix, seed {seed}")

        # With unbounded liquidity and proportional cash, order bounds and funding,
        # doubling notionals preserves order eligibility and doubles quantities and equity.
        scaled = replace(plan, capital=plan.capital * 2, amount=plan.amount * 2,
                         minimum=plan.minimum * 2, limit=plan.limit * 2)
        check_case(cli, scaled, bars, work)
        scaled_orders, scaled_equity = observed(work)
        for before, after in zip(orders, scaled_orders, strict=True):
            for field in ("strategy", "signal_time", "execution_time", "side", "status", "price"):
                if before[field] != after[field]:
                    raise AssertionError(f"scaling changed {field}, seed {seed}")
            for field in ("cash", "fee", "quantity"):
                compare_number(field, after[field], D(before[field]) * 2)
        for before, after in zip(equity, scaled_equity, strict=True):
            compare_number("scaled equity", after, D(before) * 2)


if __name__ == "__main__":
    with TemporaryDirectory() as tmp:
        check_relations(Path(sys.argv[1]).resolve(), Path(tmp))
    print("Matched repeat, future suffix and nominal scaling relations for DCA and DipDCA")
