# Benchmarks

`scripts/bench.py` times each scenario separately and writes `bench-results/<utc-date>-<short-sha>.json` (git-ignored) with a metadata block and per-scenario results. The fixture comes from `scripts/gen_fixture.py`, which is deterministic for a given `--bars` and `--seed`.

## Commands

```
cargo build --release --locked
python scripts/gen_fixture.py --bars 1000 --seed 1 --out a.csv
python scripts/gen_fixture.py --bars 1000 --seed 1 --out b.csv   # must match a.csv byte-for-byte
cargo run --release --locked -p qbt-engine --example bench_indicators -- a.csv 3
python scripts/bench.py --bars 100000 --seed 1 --repeats 5 --workers 1,4
```

Build profile for the harness: `cargo build --release --locked`. Each scenario runs once as warm-up, then `--repeats` times.

## Scenarios

| id | What it measures |
| --- | --- |
| `load` | `qbt inspect-dataset` (CSV load and validation) |
| `indicators` | `sma(20)`, `sma(200)`, `rolling_vol(30)` on the loaded closes, from `bench_indicators` (wall time only, no peak memory) |
| `single` | `qbt run --strategy MomentumSMA` (one simulation) |
| `comparison` | `qbt run --strategy all` |
| `walk_forward` | `qbt walk-forward --train 1 --test 1 --step 1` |
| `search` | Parameter search. Marked `unmeasured` until `qbt search` exists in the build |

Per scenario the JSON records `seconds`, `median`, `min`, `max`, `spread_pct`, `peak_rss_kib` and `checksum` (SHA-256 of the primary output). A checksum that differs between repeats marks the scenario `nondeterministic`.

Peak memory is `ru_maxrss` on Linux and macOS. On other systems it is `null`.

## Comparing two commits

Run the harness on both commits with the same `--bars`, `--seed`, `--repeats` and `--workers`. Compare medians. A difference smaller than the larger of the two spreads is noise.

## Baseline

One real run on the `feature/81-research-benchmarks` worktree (uncommitted files present, so `git_dirty` is `true`). Command: `python scripts/bench.py --bars 5000 --repeats 2 --workers 1`.

Hardware: Windows 11, AMD64 (AMD Family 25 Model 80), 12 logical CPUs, total RAM not read (`null`), peak memory unmeasured on Windows. Toolchain: rustc 1.99.1, cargo 1.99.1.

Fixture: 5000 bars, seed 1, SHA-256 `5436c39b34da36ef23f4708e584757f537f958b31907129c0943bac4ee807eba`.

Two repeats give a very rough spread estimate. Treat these numbers as a smoke baseline, not a performance claim.

| Scenario | Workers | Status | Median s | Min s | Max s | Spread % | Peak RSS KiB | Checksum |
|---|---|---|---|---|---|---|---|---|
| load | 1 | ok | 0.0412635 | 0.038817 | 0.04371 | 11.86 | n/a | c5e32d4625b0 |
| indicators | 1 | ok | 0.0002285 | 0.000211 | 0.000246 | 15.32 | n/a | 28d44bb65269 |
| single | 1 | ok | 0.0589095 | 0.056546 | 0.061273 | 8.02 | n/a | b3d53dd52d92 |
| comparison | 1 | ok | 0.105238 | 0.092051 | 0.118425 | 25.06 | n/a | 8f13d563acb3 |
| walk_forward | 1 | ok | 0.0449985 | 0.043703 | 0.046294 | 5.76 | n/a | 164d19e23b2c |
| search | 1 | unmeasured: `qbt search` not available in this build | | | | | | |

The `indicators` row is the sum of the first timed pass over the three indicators.

## Scenarios to add

- Portfolio (#74): one row per portfolio command.
- Stress (#77): one row per stress scenario.
- Paper trading (#82): one row per paper-trading command.
- Search (#69): replace the `unmeasured` row with a 4×5 MomentumSMA grid once `qbt search` is in the build.

Each new feature PR should add its scenario row.
