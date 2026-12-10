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
| `search` | 4×5 MomentumSMA grid search using the requested worker count. Marked `unmeasured` until `qbt search` exists in the build |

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

## Scenarios to add to the legacy smoke harness

- Portfolio (#74): one row per portfolio command.
- Stress (#77): one row per stress scenario.
- Paper trading (#82): one row per paper-trading command.

Each new feature PR should add its scenario row.

## Research scaling baseline (#276)

Use the opt-in harness to measure a **release** binary with identical offline
fixtures before considering worker-capacity or engine changes:

```bash
cargo build --release --locked -p qbt-cli
python scripts/bench_research.py --qbt target/release/qbt --repeats 20 \
  --workers 1 4 --out bench-results/research-before.json
# Build the candidate in a separate checkout; reuse this harness and workload.
python scripts/bench_research.py --qbt /path/to/candidate/target/release/qbt \
  --repeats 20 --workers 1 4 --compare-to bench-results/research-before.json \
  --out bench-results/research-after.json
```

The default scale is 100,000 hourly bars, 20 independently seeded portfolio
legs with 25,000 bars each, and 100 MomentumSMA search trials. Tune
`--bars`, `--portfolio-bars`, `--legs` and `--seed` for controlled comparisons.
For a quick real-CLI smoke, use `--bars 360 --portfolio-bars 120 --legs 3
--workers 1 2 --repeats 2`. No services, network calls or trading credentials
are used. FIFO's synthetic path requires the opt-in volume-capped v3 model.

| Case | Workload |
| --- | --- |
| `load_history` | CSV loading and validation through `inspect-dataset` |
| `long_history` | MomentumSMA on the same long history; HTML, summary, ledger and equity |
| `fifo_partial_sells` | Many thin-liquidity sells of FIFO lots under volume-capped v3; requires at least two partial sells per complete 12-bar cycle |
| `wide_portfolio` | Independent series, a shared cash account, v2 valuation metrics and all four artifacts |
| `search` | Full 10×10 grid with the requested workers; heatmap rendering timed separately |

Each case has one warm-up followed by 20 measured repeats by default. It records
wall time, nearest-rank p95,
spread, and process CPU and peak RSS where wait4 provides them (Linux/macOS).
A fresh, small timing process avoids inheriting the dataset generator’s RSS
before exec; very small commands can still inherit the probe’s baseline.
The p95 of fewer than 20 repeats is the maximum or close to it; small smokes
are correctness evidence, not capacity forecasts. CLI timing includes startup,
I/O and reporting unless a stage is explicitly separate. Fixture preparation,
standalone history load, and search-report rendering are separate measurements;
do not estimate internal simulator time by subtracting them. Normalized CPU
seconds per 1,000 estimated input-bar visits or per trial are **process CPU
time**, not wall time multiplied by configured worker count, and are not hosted
worker-seconds.

Reports include host and CPU-affinity information, requested workers, exact CLI
SHA-256, harness Git revision/dirty status, workload parameters and fixture
hashes. Record the CLI build commit, toolchain and flags alongside the report
when benchmarking a separately built binary; the harness Git revision denotes
the harness only. Freeze the binary, keep fonts and plotting dependencies the
same and run on a quiet machine. Each run verifies identical raw output across
repeats and equivalent output across worker counts. An optional candidate
comparison checks equivalent output across builds, refuses mismatched inputs and
exits nonzero on changed artifacts. The only omitted field in semantic
comparison is search JSON's executable fingerprint; the raw hash and
fingerprint are still retained. Intentional output changes need an explicit
diff and review, not a silently refreshed baseline.

This is the offline research slice of #276. Before sizing shared-service
workers, test the actual API/worker stack on a **disposable** PostgreSQL and
object store with representative retained run history. Collect submission to
completion p95 for a fixed arrival schedule, queue age, process/container RSS,
database pool waits/timeouts and connections, stage times and bytes transferred
for dataset reads and artifact publication. Capture an
`EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)` of the production queue-metrics
aggregation against the same seeded run history. Record dataset and deployment
digests, lease/pool/worker settings, state distribution and warm/cold storage
conditions; verify the returned artifacts against the single-run reference.
The research report does not measure those hosted service limits.

## Disposable service benchmark (#276)

Run the real API, worker, PostgreSQL and RustFS on a quiet **Linux** machine as
an unprivileged user. Use platform requirements from the lock file and locally
installed PostgreSQL 16 binaries and RustFS. Build the release CLI from the same
source. The harness does not download tools, use an existing DSN or bucket,
reuse credentials, contact cloud services, or change worker settings outside the
temporary stack. It creates randomized loopback endpoints, a temporary database
and object directory, and tears the processes and data down on exit.

```bash
cargo build --release --locked -p qbt-cli
mkdir -p bench-results
python apps/platform/bench_service.py \
  --qbt target/release/qbt --pg-bin /usr/lib/postgresql/16/bin \
  --rustfs /path/to/rustfs --out bench-results/service-w2.json \
  --bars 20000 --runs 20 --retained 10000 --workers 2 --pool-max 2 --interval .25
```

For a small smoke, use `--bars 360 --runs 3 --retained 100 --workers 2`.
Compare one and two workers on the same host and keep the other flags,
executable hashes, revision, Python dependencies, fonts and other host
activity fixed. Repeat the **whole** command with a new report filename.
`--interval 0` sends a burst with at most eight in-flight submissions; all
runs preserve the same DCA spec and must match a single-run reference on
all five artifacts byte-for-byte. The run fails on mismatched outputs,
failed jobs, retries, or missing measurements.

The report records submission and scheduling overhead, database timestamps
from acceptance to completion (p95, median and range), time queued and
processing, per-worker elapsed seconds per 1,000 input bars, API/worker
PID RSS sampled at 250 ms, database connection and queue peaks, and native
connection-pool counters (including startup, the reference and verification).
It measures worker-side object dataset reads, CLI execution, artifact
staging, and the full finish transaction; finish includes staging, so stage
timings must not be added together. Stage bytes represent payload sizes:
staging PUTs and reads back each object, so the recorded artifact bytes are
the one-direction payload, not network bytes or client verification traffic.
The report includes the exact production queue aggregation's
`EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)` against seeded terminal history,
with counts by state. The seeded rows do not populate historical objects.

This is a local-mode, warm fixture workload on a disposable stack, **not**
a production capacity forecast. Short-lived peaks can fall between samples.
PID RSS excludes Rust child processes, PostgreSQL and RustFS; the offline
research harness separately captures CLI peak RSS. The service run does not
test shared access, network storage latency, container limits, cold caches,
multi-tenant retained history, or a proposed production deployment. Collect
those measurements at representative scale before raising worker capacity.
