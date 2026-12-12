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
and binary is outside this initial comparison. This DCA interpreter excludes external
flows, other bar intervals, unbounded allowances and multi-leg accounts. Add a hand-calculated transition
before extending the interpreter and exercise it against the CLI before
expanding the generator.

## FIFO and volume-capped execution

The second interpreter uses a public accumulate rule. A higher close signals a
16-unit notional buy. A lower close with a position signals a sale of the
position. Both execute at the next open. Each closed lot uses its own
fee-inclusive basis. A separate Rust integration test reads the same frozen
three-sale fixture and compares every trade field in the engine's trade log.
The fixture has two buys at different prices and a partial exit spanning three
opens. Reversing FIFO changes which trade receives the first gain.

| PR coverage | Verified output |
| --- | --- |
| 1,000 DCA and DipDCA cases | UTC rollover, reserve, capped allowance, rejected and filled orders, per-close equity |
| 189 bounded liquidity cases | All 27 three-close direction sequences on one price/volume grid, under next_open_v2 and cancel/carry on volume_capped v1, v2 and v3 |
| 4 fresh-entry boundary cases + 63 liquidity seeds | Variable price, volume, order and fill minimums, ordered events, per-close equity and FIFO-derived trade count, win rate and profit factor |
| Production metamorphic checks | Byte-identical repeated ledger/equity files, prefix invariance after changing future bars, proportional scaling of cash and notionals with unlimited liquidity |
| Frozen FIFO lot fixture | Exact entry/exit times, fee-adjusted prices, quantities and realized PnL |

The liquidity suite bounds its arithmetic with binary-exact prices, fees and
liquidity. It models zero volume, same-side suppression, opposite signals,
expiry and partial fills. It uses no external cash flow, daily cap or slippage.
The DCA suite tests those buy-budget and slippage behaviors separately. The
liquidity interpreter tracks realized and unrealized PnL, pending order origin,
side, remaining size and retries. The public CLI exposes events and account
summaries. The per-bar internal pending queue and arbitrary floating-point dust
remain outside direct production parity. Existing CLI search tests cover worker
count determinism separately.

From the repository root:

```sh
python3 verification/reference/compare_liquidity.py target/release/qbt
python3 verification/reference/compare_liquidity.py target/release/qbt --case 203 --cases 1
python3 verification/reference/check_relations.py target/release/qbt
cargo test --locked -p qbt-engine --test reference_fifo
```

The existing nightly property workflow adds 2,048 DCA and 512 liquidity cases
from a rotating UTC-day seed. Each CLI invocation has a 30-second timeout.
On a generated-case failure the runner saves the original inputs, CLI arguments
and available outputs in a unique directory under `reference-failures/`.
Each bundle includes the CLI's SHA-256 and the harness checkout SHA when available.
CI also supplies the CLI build-source SHA; when replaying with a locally supplied
binary of unknown provenance that source field stays null. For localized
comparison failures, the runner replays prefixes of two or more bars and
saves the shortest one with the same diagnostic. Missing or extra ledger
events match by execution time, side, status and signal time. Aggregate
trade counts and malformed output retain the original case without claiming a
localized prefix. This shrinks the time horizon only. CI retains evidence for seven days on PRs and fourteen days
on scheduled runs. Use `--failure-dir` to choose another local destination.

## Engine state parity (RES-01 / RES-02)

Run `python3 verification/reference/state_parity.py` from the repository root
after Cargo has fetched the locked engine dependencies. The driver invokes a
test-only Rust exporter offline. Pass `--release` to reuse a release build.
PR CI runs both generated cohorts plus one frozen nine-bar FIFO regression.
Nightly CI repeats the frozen case and both larger rotating cohorts. Every case
is classified by `oracle_support(case)` before batching: generated cases must
fall inside the supported oracle domain, and four fixed oracle-boundary probes
are routed to the unsupported counter by content: an unbounded daily allowance,
15-minute bars, MomentumSMA, and external cash flows. Multi-leg accounts are
outside the single-asset exporter and have no probe here. A probe must produce
a valid trace envelope, exact per-bar UTC timestamps, the supported row schema,
and finite numeric fields in the production exporter, but has no independent
reference result. The summary reports these separately by reason as
unsupported, never as matched cases. Missing traces, non-finite fields, or
engine errors for probes fail the job rather than inflating that count. These
probes are examples, not an inventory of every input outside the oracle’s scope.

Trace version 1 records the actual portfolio, FIFO lots' fee-adjusted cost basis,
closed-trade PnL, reserve and carried order after each open. Each close row
includes that open's ordered ledger and its close signal. The final signal is
observed with the final causal prefix and account, without executing an extra
open. For the supported domain, the engine and Decimal reference must agree on
cash, position, closing equity, realized/unrealized PnL, reserve, every fee and
fill, carry side/origin/remaining size/retries, and the end-of-data decision.
In the 1,000 buy-only DCA/DipDCA cases, realized PnL stays zero, the carry
queue stays empty, and unrealized PnL equals equity less starting capital.
These cases check daily allowance indirectly through fills and skip reasons;
the internal spent counter is outside the comparison. The 256 liquidity cases
and frozen FIFO regression exercise sales, realized lot PnL and carry transitions.
Intermediate ledger rows report post-event cash. FIFO state and the carry queue
are sampled after the entire open finishes processing. Numeric tolerances match
the CLI tests. Event counts, UTC times, sides, statuses and retry counts are exact.

Only the test build exposes the carry queue. Production runtime and serialization
are unchanged. The earlier limitation on private state applies to the CLI-only
suite. The bounded generators cover valid hourly single-asset inputs. Malformed
CLI output and invalid configuration checks run separately from generated trading
scenarios. External flows, multi-leg accounts and arbitrary binary64 dust remain
outside the declared reference domain.

For a mismatch, use the family and seed to replay the generated input, e.g.
`python3 verification/reference/state_parity.py --seed 193 --liquidity 1 --next-open 0`.
Failure artifacts contain the full input, expected and observed rows. The runner
also re-executes the prefix ending on the first mismatching close. It labels the
prefix reproduced only if the same discrepancy recurs.

| Local engine mutation (discarded after each run) | First divergent case / field | Reproducing prefix |
| --- | --- | --- |
| Stamp execution on the signal bar | next_open-0, execution timestamp | 2 bars |
| Omit buy fee | next_open-6, event fee | 2 bars |
| Execute a fresh order twice | next_open-0, cash | 2 bars |
| Debit half the buy cost | next_open-0, cash | 2 bars |
| Consume newest lot first in the legacy sell path | liquidity-193, realized PnL | 9 bars |

The last counterexample is checked in as `fifo_state_regression.json`. Its
ninth close has realized PnL of −11. Reversing the lot order produced −2.
