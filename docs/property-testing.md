# Engine and replay property tests

Pull-request CI samples 256 generated hourly price series. The engine suite
tests both next-open and volume-capped execution (versions 1 and 2, both
cancel and carry). It reconstructs the cash and long-only position from actual
filled and partially filled ledger events, compares every bar's mark-to-market
equity, and checks when fills are allowed. The daily budget is a **buy
notional** cap, with fees counted when enabled; the volume cap is a separate
**quantity** constraint based on the last closed bar. A carried remainder can
fill at a later open, but never on the signal bar.

The CLI test samples up to 32 release cases (8 in debug) because each one invokes both `qbt run`
and `qbt replay` with a saved manifest. It requires a real fill and compares
the emitted ledger CSV bytes. It does not substitute an engine-only round trip
for the CLI's actual manifest and ledger paths.

Run both tests locally:

```sh
PROPTEST_CASES=256 cargo test --release --locked -p qbt-engine --test properties
cargo test --release --locked -p qbt-cli --test property_replay
```

The suites have fixed default seeds for repeatable CI. The nightly workflow
runs 2,048 engine cases with a seed derived from its UTC calendar date. To
reproduce a wide run or sample a different sequence locally, set
`PROPTEST_RNG_SEED` to an integer before invoking Cargo. Proptest writes a
shrunk failing seed to the suite's `proptest-regressions/` file; commit the
seed alongside a fix so the suite replays that case before generating new
ones. For a CI-only failure, retain the logged calendar seed or regression
seed when transferring it to a local checkout.

This suite does not fuzz file parsers or claim exhaustive strategy coverage.
Walk-forward training isolation and search worker parity remain separate
from these ledger and replay properties.
