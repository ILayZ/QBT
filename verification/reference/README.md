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
