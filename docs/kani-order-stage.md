# Advisory Kani check for carried-order staging

This spike verified the engine's actual [carry policy][policy], a small
branching helper used by both the open's sell pass and the carried-order
handler. The proof harness imports that source directly; it does not
duplicate the engine implementation or pull in the full workspace.

The harness explores **all 18 combinations** of validated execution
versions (1 and 2), pending side (none, buy, sell), and fresh side (hold,
buy, sell), with no assumptions filtering inputs. Both ordinary buy and
buy-from-reserve are mapped to buy by the production adapter. A pending
sell is a remaining quantity, not the original notional. Unit tests check
that the adapter and extracted decision preserve the previous guards,
and existing ledger tests exercise actual v1 and v2 fill/cancel ordering
through the backtester.

The verified result is one of: process the carry in the sell pass, defer
it until the buy pass, or cancel it before any carried fill. In particular,
v2 cancels an opposite-side carry before it consumes capacity; v1 still
defers a carried buy. The helper and harness have no loops, so no custom
unwind bound is needed. The check does **not** prove the backtest loop,
fills, balances, price arithmetic, order sizing, timing, data parsing or
broker behavior. Keep the existing ledger/replay properties and integration
tests.

## Reproduce

On Linux x86-64 with `rustup`, `curl`, GNU coreutils and Bash:

```sh
bash verification/kani/check.sh
```

The script verifies the upstream [Kani 0.68.0][kani] release archive's
SHA-256 and uses its pinned Rust nightly (2026-08-21) and bundled CBMC
(6.11.0). It fails if the proof fails, times out, or does not show all
four coverage witnesses. The path-filtered GitHub Actions job is advisory
and is also available on manual dispatch. The job has a timeout and
retains a log with printable concrete playback cases, including on failure.

For a mutation check in a **disposable** checkout, change `version == 2` to
`version == 1` in [carry_policy.rs][policy] and rerun the script. The spike
confirmed that the correct code passed with four coverage witnesses and
that the mutation returned an assertion counterexample for v2 with a
carried buy and fresh sell. Do not retain the mutation. This checks that the
harness can detect a wrong branch rather than merely that the tool runs.

[policy]: ../crates/qbt-engine/src/backtest/execution/models/carry_policy.rs
[kani]: https://github.com/model-checking/kani/releases/tag/kani-0.68.0
