# Next-open reference and differential tests

This first increment of #371 and #375 covers one asset, contiguous hourly UTC bars,
starting cash, the default next-open policy, DCA interval buys and DipDCA reserve
buys. The README sections on buy budgets and DipDCA specify the order of events.
At the execution open, roll the daily allowance, allocate any new reserve and
attempt the previous close's signal. Mark the portfolio at the current close
and evaluate that close for the next open. An unexecuted last-close signal is
visible as pending in the reference trace. It has no row in the CLI ledger.

The interpreter consumes bars in order using standard-library Decimal arithmetic
at 50 significant digits with round-half-even. It never rounds to currency cents.
Version 1 returns ordered bar states with UTC epoch seconds, cash, position,
equity, spent daily allowance, reserve, pending signal timestamp and the optional
execution event. All monetary values in memory are Decimals. The runner compares
every ledger row and every closing equity value from the actual CLI. Row counts,
order, strategy, status, side and timestamps must match exactly. For each of
price, quantity, fee, cash and equity, an absolute floor of 1e-12 and relative
tolerance of 1e-12 accommodate binary64 output. Non-finite results fail.

From the repository root, using Python 3.10+ and a built CLI:

```sh
python3 -m unittest discover -s verification/reference -v
python3 verification/reference/compare_cli.py target/release/qbt
python3 verification/reference/compare_cli.py target/release/qbt --seed 17 --cases 1
```

The E2E CI job runs both commands against the release binary from its build job. The
default 1,000 seeds alternate strategies, cross UTC midnight and vary prices,
capital, order sizes, fees, slippage, minimum and daily allowance. DipDCA cases
vary the lookback from 2 to 6 closes and the drop across 6.25%, 12.5%, 25%
and 50%, each exactly representable in binary64. Hand-calculated
examples anchor the oracle separately. The existing engine property tests,
CLI replay tests and Kani carry-policy harness continue to cover their respective
invariants. This suite does not infer a production pending order, position or
reserve from an equity match.

The generator uses a finite daily limit and ordinary, bounded values. Behavior
at binary64 decision thresholds that cannot be represented exactly in decimal
and binary is outside this initial comparison. FIFO sells, volume caps,
carry/cancel, external flows, other bar intervals, unbounded allowances and
multi-leg accounts are outside this version. Add a hand-calculated transition
before extending the interpreter and exercise it against the CLI before
expanding the generator. Larger scheduled runs and counterexample minimization
remain open under #375.
