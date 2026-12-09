# QBT platform architecture

## Implemented baseline

QBT is a local-first backtesting platform. The Rust engine implements strategy decisions, next-open execution, accounting and metrics. The CLI loads data, resolves strategy settings, invokes the engine and renders artifacts. The local web application and HTTP API expose the same engine through a PostgreSQL-backed job queue and a separately runnable worker. The worker invokes the pinned CLI executable. All components live in this repository.

| Component | Ownership and interface |
| --- | --- |
| `crates/qbt-engine` | `run::RunSpec`, strategy registry, simulation, window evaluation and metrics |
| `crates/qbt-report` | Saved report data, JSON exports and self-contained HTML rendering |
| `apps/cli` | Dataset inspection, run resolution, execution, replay and report generation |
| `apps/platform` | Web form and history, project membership, dataset catalog, submission, leases, cancellation and artifact publication |
| PostgreSQL and optional private object storage | Project-scoped catalog and transactional publication state. Dataset and artifact bytes may use private object storage. |

The [platform service guide](../apps/platform/README.md) documents the deployed HTTP contract. A client uploads CSV or Parquet bytes to `POST /v1/datasets`. QBT detects and validates consecutive bars for one symbol at intervals of 1m, 5m, 15m, 30m, 1h, 4h or 1d. A single bar defaults to 1h. Submission to `POST /v1/runs` resolves settings against the dataset and engine build. The same project-scoped idempotency key and validated input return the existing run. Run details expose the effective spec, progress and published artifacts. A worker claims a lease, executes outside the claim transaction, then publishes only while it owns the attempt. Cancellation revokes the attempt. Exact repeat uses the frozen definition and dataset and requires the matching build.

Single and comparison runs preserve signal-at-close and next-open-fill timing. Compared strategies have independent accounts. Ledgers record fills and skips, fees, budget effects and cash. Existing fixed-parameter window evaluation starts each test with fresh capital; indicators warm up on the preceding train bars. Undefined ratios are null in JSON. HTML, summaries, equity, ledgers and replay manifests are outputs of the same simulation. User-defined named bar rules already run through the CLI and platform. Keep the [existing rule example](../examples/close-above-open.json) as a compatibility fixture.

## Paper-first agents direction

Build agents as a separate application in this monorepo. Existing QBT components stay independent, while the agents application uses QBT for historical replay and baselines. Agent proposals never place orders directly: deterministic risk and a paper-only executor own that boundary. See [agent MVP architecture](agents-mvp.md) for boundaries, invariants, rollout and linked work.

## Research architecture decision

The November 29 comparison covered NautilusTrader, QuantConnect/LEAN, VectorBT, Freqtrade, TradingView/Pine Script, Backtrader and Coinrule. The main gap was the path from a strategy idea to a reproducible research result. Extend the existing engine and worker with the modules below. Scale by adding workers within measured resource budgets. Keep a single execution and accounting implementation for CLI, web, SDK and agent clients.

| Boundary | Input → output | Invariant |
| --- | --- | --- |
| Data adapters and catalog | Source pages or local file → validated immutable snapshot with symbol, interval, UTC coverage and content identity | Acquisition can use the network. Replay reads frozen bytes. Distinguish source-byte checksum from any future canonical-series hash. |
| Strategy compiler and indicator registry | Built-in or versioned rule → validated, typed AST and resolved parameters | Indicators consume only available bars and expose warm-up and reset semantics. Historical manifests keep their versioned interpretation. |
| Execution and portfolio accounting | Timestamped decisions + execution policy → fills, skips, cash and positions | Freeze event ordering, costs and budget semantics. A multi-asset portfolio shares cash, while `budget.daily_limit` stays per leg (not account-wide). A strategy comparison continues to use separate accounts. |
| Experiment runner | Dataset IDs, resolved spec, search space, seed and evaluation mode → bounded trials and result index | Persist trial inputs, objective direction, stable tie-break and failed trials. Fit on training data and score frozen parameters on subsequent test data. |
| Robustness and reporting | Decision traces, trial results or a baseline plus seeded shocks → diagnostics and versioned artifacts | Record sample design, units and undefined values. Every cell or diagnostic points back to its input run or trial. |
| Visual editor, MCP and Python SDK | User or agent request → validated definition or project-scoped API call | The engine owns semantics. Generated strategies are reviewable data. The worker owns execution and publication. |
| Paper session | Incremental bars and saved session state → simulated ledger and checkpoints | Reuse the historical evaluator and fill model, persist cursors and deduplicate after restart. |

### Reproducing a research experiment

Freeze dataset versions, engine identity, strategy schema and parameters, interval, evaluation mode, execution policy and capital/budgets when accepting a run. A batch adds the objective, parameter domain, seed and trial limit. An optimized window adds the train/test boundaries, selected trial and frozen winning parameters for each fold. Store these identifiers and the artifact checksums alongside the published result. Repeating an experiment reuses this specification. Editing a copy resolves a new one. Read old manifests using their original defaults and reject unsupported versions explicitly.

### Dataset I/O compatibility

QBT uses the Arrow/Parquet 59 writer for dataset output. It preserves the
legacy float column-order metadata understood by Polars 0.42, so datasets can
move between the old and new binaries without rewriting existing files. Do
not move to an Arrow writer that emits newer column-order tags until the
supported legacy readers handle them, or equivalent compatible output has
passed both cross-version round-trip tests.

Parquet output stores timestamps as whole milliseconds, the unit legacy
readers expect. Parquet input may carry finer units, so writing a series with a
sub-millisecond or leap-second timestamp fails with the bar position before the
output file is created or truncated; the error says that nothing was written
and the source data is unchanged. A rejected write leaves the destination
and the source untouched and never rounds the timestamps; keep the original
file or reduce precision explicitly upstream. An accepted write still creates
or replaces its destination path.

Parquet input is capped at 10 million rows per file (about 19 years of
one-minute bars). CSV has no equivalent row cap. Both loaders reject
duplicate required OHLCV column names.

For CSV numeric cells, QBT parses integer tokens before decimal tokens, so
integer `-0` loads as positive zero while explicit `-0.0` keeps its sign.
Polars inferred a type for the whole column, so integer `-0` in a mixed
decimal column can change that dataset's bar digest.

### Delivery and verification

Start the indicator registry, DSL contract, timeframes, ingestion adapter and parameter search in parallel. Coordinate registry signatures between the indicator and DSL owners, the interval descriptor between ingestion and timeframes, and changes to shared CLI flags and manifest schemas before merging. Search can start with built-in strategies and hourly fixtures. The editor and AI builder consume the same validated representation. Start portfolio accounting after the event clock and execution policies settle.

Keep release readiness on the existing operations and QA tracks. Test each changed path on an identified commit, including legacy rule replay, hourly budgets and fixed windows when relevant. Compare machine-readable artifacts on a pinned fixture and record commands, expected and observed outcomes. A merged fix alone does not establish a regression pass on the release commit.

## Implementation issues

| Issue | Deliverable | Prerequisites |
| --- | --- | --- |
| [QBT-01](https://github.com/ILayZ/QBT/issues/65) | Shared indicator library | Existing baseline |
| [QBT-02](https://github.com/ILayZ/QBT/issues/66) | Versioned strategy DSL, AST and validator | Existing baseline |
| [QBT-03](https://github.com/ILayZ/QBT/issues/67) | Configurable bar timeframes | Existing baseline |
| [QBT-04](https://github.com/ILayZ/QBT/issues/68) | Market-data adapter and immutable snapshots | Existing baseline |
| [QBT-05](https://github.com/ILayZ/QBT/issues/69) | Deterministic grid and random parameter search | Existing baseline |
| [QBT-06](https://github.com/ILayZ/QBT/issues/70) | Pluggable order execution models | Existing baseline |
| [QBT-07](https://github.com/ILayZ/QBT/issues/71) | Train-only walk-forward optimization | QBT-05 |
| [QBT-08](https://github.com/ILayZ/QBT/issues/72) | Visual strategy editor | QBT-01, QBT-02 |
| [QBT-09](https://github.com/ILayZ/QBT/issues/73) | Parameter heatmap | QBT-05 |
| [QBT-10](https://github.com/ILayZ/QBT/issues/74) | Multi-asset portfolio simulation | QBT-03, QBT-06 |
| [QBT-11](https://github.com/ILayZ/QBT/issues/75) | External cash flows, TWR and XIRR | QBT-10 |
| [QBT-12](https://github.com/ILayZ/QBT/issues/76) | Look-ahead diagnostics | QBT-01, QBT-02 |
| [QBT-13](https://github.com/ILayZ/QBT/issues/77) | Monte Carlo and stress scenarios | QBT-05, QBT-06 |
| [QBT-14](https://github.com/ILayZ/QBT/issues/78) | Local MCP server for research runs | QBT-02 |
| [QBT-15](https://github.com/ILayZ/QBT/issues/79) | AI-assisted strategy builder | QBT-02, QBT-08 |
| [QBT-16](https://github.com/ILayZ/QBT/issues/80) | Python SDK for the local platform | Existing baseline |
| [QBT-17](https://github.com/ILayZ/QBT/issues/81) | Research performance benchmarks | Existing baseline |
| [QBT-18](https://github.com/ILayZ/QBT/issues/82) | Paper-trading simulation | QBT-02, QBT-04, QBT-06 |
