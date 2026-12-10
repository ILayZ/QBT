# QBT

**A fast, scriptable, reproducible backtesting engine for retail traders and quant hobbyists.**

Run a strategy over your own OHLCV data in seconds, get risk-adjusted metrics and a
self-contained HTML report — no cloud subscription, no lock-in, no waiting.

QBT is the simulation engine for a strategy-testing platform. See the [platform architecture](docs/architecture.md) for the proposed service boundaries, run contract and delivery plan.

## Why

Most retail traders who want to backtest a strategy are forced into either:

- Heavy cloud platforms (paid, slow, closed source), or
- Complex Python notebooks (dependency hell, slow on large data).

`qbt` is a single self-contained CLI binary; on Linux it needs the system
fontconfig library at runtime. It reads CSV or Parquet, runs a
strategy, computes standard performance and risk metrics, and writes an HTML report.
Fast, reproducible, and yours.

## Features

- **Single self-contained binary** — no language runtime or package manager; Linux requires the system fontconfig library.
- **Real backtesting** — configurable initial capital, trading fee, slippage, risk-free rate.
- **Built-in strategies:** DCA, DipDCA, MomentumSMA, VolAdjustedDCA and RegimeSwitch.
- **[User-defined rule documents](#rule-documents):** run with `qbt run --strategy @rule.json` or check a document with `qbt validate-rule --input rule.json`.
- **Windowed evaluation** — each test window starts with fresh capital and indicators. The CLI uses fixed parameters. It reports mean window return and the fraction of profitable windows.
- **Metrics:** total/annualized return, Sharpe, Sortino, max drawdown, win rate, profit factor, volatility.
- **HTML report** — self-contained, shareable, with charts.
- **Fast** — Rust + Arrow; handles large datasets without notebooks.

## Install

On Debian or Ubuntu, install the native build dependencies and make sure Rust stable is available (for example, through [rustup](https://rustup.rs/)):

```bash
sudo apt-get update
sudo apt-get install -y build-essential pkg-config libfontconfig1-dev
git clone https://github.com/ILayZ/QBT.git qbt
cd qbt
cargo build --release
export PATH="$PWD/target/release:$PATH"
```

The build creates `target/release/qbt`. The `PATH` command makes `qbt` available to the examples below while you remain in this repository. Each run writes its HTML report to the path given by `--output` (or `report.html` by default).

The [local HTTP service](apps/platform/README.md) validates and catalogs CSV and Parquet datasets, queues runs and serves reports, order ledgers and replay manifests.

Use the [Python SDK](sdk/python/README.md) to submit runs and download artifacts from that service.

## Repository layout

The root Cargo workspace builds `qbt-engine` (`crates/qbt-engine`), `qbt-report` (`crates/qbt-report`) and `qbt-cli` (`apps/cli`). Run `cargo test --workspace --locked` to test all packages, or `cargo run -p qbt-cli -- strategies` to launch the CLI during development.

## Quick start

```bash
# List available strategies
qbt strategies --verbose

# Run a DCA backtest on hourly OHLCV data
qbt run \
  --input data/sample_btc_1h.csv \
  --strategy DCA \
  --dca-interval 24 \
  --dca-amount 100 \
  --capital 10000 \
  --fee 0.001 \
  --output report.html

# Walk-forward validation of a momentum strategy
qbt walk-forward \
  --input data/sample_btc_1h.csv \
  --strategy MomentumSMA \
  --train 1 --test 1 --step 1 \
  --output wf_report.html

# Search a bounded parameter grid
qbt search \
  --input data/sample_btc_1h.csv \
  --spec search.json \
  --output search-results.json
```

The DCA run writes `report.html` in the repository directory. Change `--output` to choose another report path.

### Paper sessions (recorded feeds)

`qbt paper` simulates one strategy on recorded CSV or Parquet bars. It has no
live data or exchange access, does not place real orders, and needs no credentials.

```bash
qbt paper --session paper-demo --feed data/sample_btc_1h.csv \
  --strategy MomentumSMA --max-bars 2000
qbt paper --session paper-demo --feed data/sample_btc_1h.csv
```

Start in an empty session directory and pass strategy/account/budget options
(or `--manifest` to reuse a saved run's spec) only on the first invocation.
Resume with the same or an overlapping feed; older rows are skipped, an
identical last bar is not applied twice, and a conflicting last bar is rejected.
Use one process per session directory. The command appends to `bars.csv` and
`orders.csv`, saves `session.json` every 100 newly accepted bars by default
(`--checkpoint-every`), and checkpoints at the end. On restart, rows written
past the checkpoint are discarded and can be replayed from the feed. Keep all
three files together. Each invocation prints one JSON summary.

### `search`

`qbt search` evaluates a bounded parameter grid or seeded random sample for one built-in strategy. The spec accepts optional `config` and `budget` objects (the same defaults as `run`), fixed strategy parameters, and domains expressed as explicit `values` or a numeric `range`:

```json
{
  "version": 1,
  "strategy": "MomentumSMA",
  "fixed": {"sell_threshold": 0.01},
  "space": [
    {"id": "lookback", "values": [10, 20, 30]},
    {"id": "buy_threshold", "range": {"start": 0.0, "stop": 0.02, "step": 0.01}}
  ],
  "method": {"grid": {}},
  "objective": {"metric": "sharpe_ratio", "direction": "maximize"}
}
```

```bash
qbt search --input data/sample_btc_1h.csv --spec search.json \
  --output search-results.json --workers 4
```

Random sampling uses `"method": {"random": {"seed": 7, "samples": 20}}`. Supported objectives are `total_return`, `cagr`, `sharpe_ratio`, `sortino_ratio`, `calmar_ratio`, `max_drawdown`, `ulcer_index`, `win_rate`, and `final_value`; direction is `maximize` or `minimize`. `max_trials` defaults to 1,000 (hard cap 10,000). Grid candidates may not exceed it; random search accepts up to 1,000,000 possible candidates. Results include each trial's strategy, metrics, errors and deterministic ranking. The output path must not already exist.

### `search-report`

Render the saved search results as a self-contained HTML heatmap:

```bash
qbt search-report --input search-results.json --output heatmap.html \
  --x lookback --y buy_threshold
```

The first two search dimensions are the default axes. A one-dimensional search uses a single row. Use `--fix id=value` for each non-axis dimension you want to hold at a domain value. The report shows a table for each combination of the remaining values, up to 50 tables. Cells distinguish unsampled combinations, failed trials, undefined scores and measured values. Select a trial cell to see its parameters and effective strategy.

## Input data format

CSV with header row and these columns:

```csv
timestamp,open,high,low,close,volume
2024-01-01T00:00:00Z,42000.00,42014.52,41968.55,41977.89,1280.79
```

- `timestamp` is an ISO 8601 datetime. QBT normalizes timestamps to UTC and requires consecutive bars in ascending order at the selected timeframe.
- A signal uses the current close and fills at the following open when funds and position allow. Equity is valued at each close. The final close signal expires.
- Prices must be finite and positive. The low and high must contain both the open and the close. Volume must be finite and nonnegative.
- Parquet uses the same column names with a datetime `timestamp` column and is limited to 10 million rows per file.

**Parquet compatibility:** Current QBT reads existing Parquet datasets, including
files written by older QBT versions. Newly written Parquet may use IEEE 754
floating-point column-order metadata that older, Polars-based QBT binaries
cannot parse. Upgrade QBT before sharing new Parquet files with those users.
For older experiment replays, keep the original dataset and the exact binary
used for the run; do not overwrite the original with a new Parquet export.

The sample at `data/sample_btc_1h.csv` contains 4,320 hourly bars. Run `qbt inspect-dataset --input data/sample_btc_1h.csv` to validate the file and print its schema version, timeframe, row count and UTC coverage as JSON. Inspection defaults to `1h`, accepts the same timeframes as `run`, and also accepts `--timeframe auto` to detect the interval from the first two bars and validate the rest of the dataset.

## Commands

### `stress`

Run one built-in strategy against fee and slippage shocks or seeded historical blocks.

```bash
qbt stress --input data/sample_btc_1h.csv --spec stress-spec.json --output stress.json --report stress.html --workers 4
```

```json
{ "version": 1, "strategy": "DCA", "fixed": {}, "config": {}, "budget": {},
  "scenarios": [
    {"id": "neutral"},
    {"id": "double_fees", "fee_multiplier": 2},
    {"id": "bootstrap_1d", "bootstrap": {"block_bars": 24, "samples": 200, "seed": 42}}
  ]
}
```

Omitted configuration and budget fields use the default run values. The baseline uses the original bars and costs. Bootstrap draws contiguous historical blocks with replacement and rebases each appended OHLC bar onto the previous synthetic close, keeping the original timestamps. The JSON records the dataset and binary fingerprints, ordered sample metrics and errors, and nearest-rank percentiles over defined values only. Changing worker count does not change the result. Output paths must be new. These historical resamples are not price forecasts.

### `run`

| Flag | Default | Description |
|------|---------|-------------|
| `--input` | *(required)* | Input CSV/Parquet (OHLCV) |
| `--timeframe` | `1h` | Input bar interval (`1m`, `5m`, `15m`, `30m`, `1h`, `4h`, or `1d`) |
| `--symbol` | *(optional)* | Market symbol for the summary and manifest |
| `--quote-currency` | *(optional)* | Quote currency for the summary and manifest |
| `--output` | `report.html` | Output HTML report path |
| `--report-data` | *(optional)* | Versioned JSON for regenerating the HTML report |
| `--strategy` | `DCA` | `DCA`, `DipDCA`, `MomentumSMA`, `VolAdjustedDCA`, `RegimeSwitch`, or `all` |
| `--dca-interval` | `24` | DCA interval in hours |
| `--dca-amount` | `100` | DCA amount per interval |
| `--capital` | `10000` | Initial capital |
| `--fee` | `0.001` | Trading fee (fraction) |
| `--slippage` | `0.0005` | Slippage (fraction) |
| `--execution` | `{"model":"next_open"}` | Execution policy JSON for `run` and `walk-forward` |
| `--risk-free` | `0.03` | Annual risk-free rate |

The timeframe sets the number of bars in a 365-day year for annualized metrics. Replay uses the timeframe recorded in the manifest and defaults to `1h` when the field is omitted. QBT converts `--dca-interval` and `--dip-lookback` from hours to bars by dividing their duration by the bar duration. The result must be a whole number of bars, with at least one bar for DCA and at least two for DipDCA. For example, on `4h` data a 24-hour DCA interval is six bars, and a one-hour interval is invalid. MomentumSMA, RegimeSwitch and VolAdjustedDCA indicator lookbacks are already measured in bars.

Compare all five strategies on independent accounts funded once at the start:

```bash
qbt run --input data/sample_btc_1h.csv --strategy all --capital 1800 \
  --order-amount 10 --daily-limit 10 --ledger orders.csv --output comparison.html
```

Each account can buy up to $10 per UTC execution day. Fees are charged on top by default.
Use `--limit-includes-fees` to count buy fees toward the cap. Sales do not replenish
the daily allowance. A buy that exceeds the remaining allowance is reduced, while a
buy with insufficient cash is skipped. No cash is deposited during the simulation.

`--order-amount` sizes each DCA or directional entry. VolAdjustedDCA divides this amount
by the number of bars per day to get its base amount:
`amount = base * (1 + min(vol * vol_scale, vol_multiplier_max))`. `vol_scale` defaults
to 10, must be finite and non-negative, and can be set with `--param vol_scale=5`
(the resolved value is recorded in manifests and `qbt strategies --json`). Without
this flag, existing sizing defaults apply. The optional CSV journal lists executed
and skipped orders with their signal and execution-bar timestamps, status, price,
filled quantity, fee and remaining cash.

Add `--min-notional 1` to skip buy and sell orders below $1 after applying the buy
budget and before fees. Skips are recorded as `below_min_notional` and consume
no cash or daily allowance. This is an order minimum: with the default next-open
execution every order fills whole, so each fill also meets it. Volume-capped
execution can split an order into smaller fills; see
[Minimum notional and partial fills](#minimum-notional-and-partial-fills). With `--strategy all`, the report plots per-bar closing
equity and compares final value against DCA, drawdown, mean invested share across
bar closes, and skipped buy counts. The cash benchmark earns zero interest.
Buy and hold invests the initial balance at the first executable open, with the
same fee, slippage and order minimum; the daily allocation limit applies only
to the five strategies.

### Volume-capped execution

To fill up to half of the previous closed bar’s volume at each open, use

```bash
qbt run --strategy @examples/close-above-open.json --input data/thin-volume-hourly.csv \
  --fee 0 --slippage 0 --ledger orders.csv --save-manifest thin.json \
  --execution '{"model":"volume_capped","version":1,"participation":0.5,"remainder":{"policy":"carry","max_bars":2}}'
```

The example buys 2 units at 01:00 UTC and 1 unit at 02:00. At 03:00 the
previous bar has zero volume and the remainder expires. Each fill counts as an
executed order. Buys consume cash, daily allowance and any DipDCA reserve in
proportion to the fill. Participation must be greater than zero and at most one.

Use `{"policy":"cancel"}` to expire the remainder immediately, or carry it for
1 to 1,000 additional opens. A carried buy retains its unfilled notional and a
carried sell retains its unfilled quantity. The carried order has first use of
the open’s volume. A new same-side signal is ignored. An opposite-side signal
cancels any still-pending remainder and can trade using the unused volume.
The ledger keeps the original signal time for each order. Saved manifests
include the selected volume policy and version.

Set `"version":2` to cancel the entire carried order before an opposite-side
signal trades. The fresh order can use the full volume at that open. This also
lets fresh sells fund other portfolio legs’ buys at the same open. Version 1
retains the behavior shown above.

#### Minimum notional and partial fills

The optional `"min_notional_scope"` field of a volume-capped policy selects what
`--min-notional` (or `budget.min_notional`) is compared with. Both scopes measure
notional at the execution price before fees.

- `"order"` (default, and the only behavior before this field existed) checks the
  order before the volume cap allocates liquidity. A fresh buy is checked after the
  daily allowance and any reserve reduce it; a fresh sell is checked at its full
  notional. A carried buy’s remaining notional is checked again at each open; when
  it is below the minimum the open records `below_min_notional`, and the remainder
  keeps carrying until it expires. A carried sell is not checked again. Each fill
  can therefore be smaller than the minimum.
- `"fill"` also requires every fill, fresh or carried, buy or sell, to be worth at
  least the minimum. When the open’s liquidity cannot provide such a fill, nothing
  executes there and the order is left whole: no ledger row, cash, daily allowance
  or reserve is used. `{"policy":"cancel"}` then records `expired`, and a carry
  retries at the next open and records `expired` when it runs out of opens. A buy
  remainder is the order’s notional less the notional already executed, and it
  is compared with the minimum under the same small rounding tolerance as each
  fill, so a remainder worth exactly the minimum carries. A buy remainder below
  the minimum can never fill, so it expires at the open that left it. A sell remainder is a quantity whose value can rise with the price, so it
  keeps carrying. Blocked fills are not counted as below-minimum buys. Order checks
  still apply: a buy that the daily allowance reduces below the minimum records
  `below_min_notional` under either scope.

```bash
qbt run --strategy @examples/close-above-open.json --input bars.csv --capital 100 \
  --fee 0 --slippage 0 --min-notional 25 --ledger orders.csv \
  --execution '{"model":"volume_capped","version":1,"participation":1,"remainder":{"policy":"carry","max_bars":2},"min_notional_scope":"fill"}'
```

With hourly bars at 99→100, 100 and 200 and a volume of 0.1, the 100 buy
meets the minimum as an order. The default scope records partial fills worth 10
and 20, while `"fill"` records none because neither open offers 25. Saved
manifests record `"min_notional_scope":"fill"` and omit the default, so the
manifest schema stays compatible: a manifest without the field, including one
saved before it existed, still parses with the order scope. That is schema
compatibility, not cross-build replay. A manifest stays pinned to the executable
fingerprint of the binary that saved it, and replay with any other build stops
with a build mismatch before running, so an old manifest replays only with its
original binary. The end-to-end replay test for this field captures and replays
with the same binary.

### Reconciled FIFO sell accounting

To opt in, pass `--execution '{"model":"next_open_v2"}'` to `qbt run`, or
set `"version":3` on a `volume_capped` policy. Volume-capped v3 keeps v2's
carry priority and opposite-side cancellation rules.

These versions retain positive lot balances instead of using a fixed quantity
cutoff. Proceeds, fees, FIFO trades, executed quantity and remaining liquidity
use the amount the lots actually give up. If an attempted partial sell is too
small to decrement the oldest lot at floating-point precision, nothing executes
at that open. No later lot is sold ahead of it. Volume-capped orders continue to
use their configured remainder policy; next-open orders do not carry. A
whole-position sell can still consume every lot.

The default `next_open` and volume-capped v1/v2 keep their historical accounting.
The new policy is saved in the run manifest; executable fingerprints still
apply as above.

### Performance ratios

Undefined ratios appear as `N/A` in HTML and `null` in JSON. Sharpe requires
positive return volatility, Sortino requires positive downside deviation, and
Calmar requires positive maximum drawdown. A constant equity curve has zero
return, volatility, and drawdown, so all three ratios are undefined. The engine's
walk-forward mean Sharpe uses windows with finite Sharpe values and is undefined
when every window has an undefined Sharpe ratio.

Win rate and profit factor are undefined until the first closed trade. Win rate
counts profitable closes as a fraction of all closes, including losses and
break-even trades. Profit factor divides realized gains by absolute realized
losses. Closed losses with zero gains yield a profit factor of zero. Realized gains
with zero losses yield `∞ (no realized losses)` in HTML and `"infinite"` in JSON.
A set of only break-even trades leaves profit factor undefined.

### Save and replay a run

```bash
qbt run --input data/sample_btc_1h.csv --strategy all --capital 1800 \
  --order-amount 10 --daily-limit 10 --ledger orders.csv \
  --output comparison.html --save-manifest experiment.json
qbt replay --manifest experiment.json --input data/sample_btc_1h.csv \
  --ledger replay.csv --output replay.html
```

The first command writes `comparison.html`, `orders.csv` and `experiment.json` in the repository directory. Choose a new manifest filename for each saved run. To replay later, keep the `experiment.json` manifest, the exact `target/release/qbt` binary used for the run, and the input dataset (`data/sample_btc_1h.csv` here). The manifest stores resolved simulation parameters and XXH3-128 fingerprints of the parsed UTC bars and CLI executable. Replay checks both fingerprints before opening its outputs. CSV files may be relocated or reformatted if they parse to identical bars. This format covers `run`, including comparisons.

### Multi-asset portfolios

Run the BTC DCA and ETH MomentumSMA strategies in [the example spec](examples/portfolio.json) on one shared cash account. Supply a separate CSV or Parquet file for every symbol, with prices expressed in the same quote currency.

```bash
qbt portfolio --spec examples/portfolio.json --input BTC=btc.csv --input ETH=eth.parquet \
  --output portfolio.html --ledger orders.csv --summary summary.json --equity equity.json \
  --save-manifest portfolio-run.json
qbt portfolio --manifest portfolio-run.json --input BTC=btc.csv --input ETH=eth.parquet \
  --output replay.html --ledger replay-orders.csv
```

The spec sets execution priority through its leg order, independent of the order of the input flags. An optional `"budget"` object (`daily_limit`, `min_notional`, `include_fees`, `entry_amount`) applies to every leg. **`daily_limit` is per leg, not account-wide:** each leg has its own allowance for each UTC date, while all legs draw on the same cash. With `"daily_limit": 100` and enough cash, two legs can each buy 80 on the same day (160 in total); shared cash is the only cross-leg constraint. The allowance counts buy notional; trading fees count toward it only when `include_fees` is `true`. With `include_fees` set to `false`, fees are still debited from the shared cash, so a leg's cash spend on a day can exceed `daily_limit`. This is the only supported scope. The HTML report shows it as “Daily buy limit scope: Per leg (legs share cash)”, and the summary JSON carries `"daily_buy_limit_scope": "per_leg"`. By default, each leg must have the same timestamp grid; set `"missing_bars": "skip"` to carry its last close through gaps and trade on its next available bar. The HTML report has a combined equity curve and a Legs table, and the ledger starts with the symbol column. Portfolio mode does not support external cash flows.

Portfolio spec `"version": 2` opts into elapsed-time annualization. CAGR uses the first and last portfolio valuation timestamps on a 365-day year; Calmar uses that CAGR and observed drawdown. Sharpe and Sortino require at least two marks and are available only when **every** leg has a fresh bar at every mark and consecutive marks are exactly one configured timeframe apart. Even a regular union of timestamps can contain stale marks for individual legs. On an incomplete or phase-shifted grid, the report explains why those two ratios are unavailable (JSON `null`). The v2 summary adds `metrics_version: 2`, `portfolio.cagr` (null when unavailable), and `valuation_calendar` with elapsed seconds, expected interval, grid completeness, and the reason if CAGR is unavailable. The equity chart indexes valuation marks rather than elapsed hours. No prices are interpolated, and equity marks and orders are unchanged. `max_reserve_wait_hours` still converts observed waiting bars to hours; it does not measure wall-clock time through missing bars. Version 1 retains the original event-count metrics and artifact format; manifest replay still requires the matching QBT build.

The manifest embeds the spec, quote currencies and per-leg hashes of the parsed bars. Replay checks the QBT executable and bar hashes and validates the embedded spec. The manifest is trusted configuration, not signed or protected against spec edits.

Portfolio files are staged beside their destinations and published only after simulation and report generation succeed. Each published file is complete, but publishing several paths is not atomic as a group: if a final rename or manifest link fails, earlier files can already have been published. A saved manifest never overwrites an existing file.

### External cash flows

Add `--cash-flows flows.csv` to `qbt run` or `qbt walk-forward` to model deposits and withdrawals independently of orders and fees. Use a `timestamp,amount` header and ISO 8601 timestamps (the same format as the price CSV):

```csv
timestamp,amount
2024-01-02T12:00:00Z,1000
2024-01-03T12:00:00Z,-250
```

Use timestamps from your dataset, strictly increasing, with one finite nonzero amount per timestamp. Positive amounts deposit cash; negative amounts withdraw cash. The flow is applied at the bar open before fills. The first bar establishes the initial valuation and cannot execute flows. Walk-forward runs independently apply flows after the initial valuation of each test window through its last bar. A flow that cannot execute in any test window is rejected. Each window starts at the configured initial capital; a withdrawal larger than that window's available cash fails the whole run, even if a full run could fund it. A withdrawal does not directly reduce the DipDCA reserve, but DipDCA buys are capped by available cash. The optional ledger records flows with status `external` and side `deposit` or `withdrawal`, separate from executed orders. For these rows, `quantity` is the absolute cash amount in the quote currency, `price` and `fee` are zero, and `cash` is the balance after the flow. Saved run manifests embed flows; replay does not need the original cash-flow CSV.

Use **TWR** (time-weighted return) to compare runs with flows. Select the same method for all runs:

- `--twr-method open-linked-v2` on `qbt run` or `qbt walk-forward` marks the existing holdings at the execution bar's open, before adding/removing cash. It links the previous-close to pre-flow-open return with the post-flow-open to close return. Fees and slippage remain in the second interval. An empty account's flat interval contributes zero return. This opt-in requires a non-empty cash-flow file and is not supported for portfolio runs. OHLC prices must be finite and strictly positive in both versions; invalid valuation intervals fail with an error rather than emitting an undefined return.
- `legacy-v1` (the default) is the historical approximation: it divides the close equity by the previous close equity plus the flow. This can misstate returns if the opening price gaps while an account has holdings. An absent `twr_method` in JSON means `legacy-v1`. New HTML labels the method; saved report-data is rendered as recorded.

To recalculate a historical run, rerun the original backtest inputs and add `--twr-method open-linked-v2`. Save a new manifest rather than modifying the original. Replay uses the method frozen in the manifest and still requires its original build. Select `legacy-v1` to reproduce the old calculation.

Sharpe, Sortino, drawdown, ulcer, and Calmar use the chosen method's adjusted returns or their compounded index; total return and CAGR use the raw equity curve and include external flows. When flows are present, Calmar uses the CAGR of the TWR index divided by its maximum drawdown, not the reported raw CAGR. **XIRR** is the investor's annualized return using actual elapsed days on a 365-day year. It is `N/A` in HTML and `null` in JSON if there is no solution in the supported range or if the investor's cash-flow signs change more than once.


### Strategy catalog

Run `qbt strategies` to list the runnable strategies. Add `--verbose` to see
their CLI parameters, aliases and fixed settings, or use `qbt strategies --json`
for the versioned catalog with parameter types, defaults and ranges.

### DipDCA

```bash
qbt run --input data/sample_btc_1h.csv --strategy DipDCA --capital 1800 \
  --order-amount 10 --dip-percent 5 --dip-lookback 168 --min-notional 1 --ledger dip.csv
```

DipDCA earmarks up to the daily allocation from existing cash at the start and
on each new UTC date. After a full trailing window (including the current close),
a close at least the configured percentage below its highest close signals a buy
at the next open. While the condition persists, each qualifying close can trigger
a purchase. The reserve covers entry fees; only fills consume it. By default a
fill may spend several days of accumulated cash. Add `--daily-limit 10` to cap
execution separately. The report includes unspent reserve and the longest time
with a funded reserve and no purchase, rounded down to whole hours.

### `walk-forward`

| Flag | Default | Description |
|------|---------|-------------|
| `--input` | *(required)* | Input CSV/Parquet |
| `--timeframe` | `1h` | Input bar interval, with the same choices as `run` |
| `--strategy` | `MomentumSMA` | Fixed strategy to evaluate |
| `--quote-currency` | optional | Quote currency for monetary values in the report |
| `--train` | `12` | History offset (30-day months) |
| `--test` | `6` | Test window (months) |
| `--step` | `6` | Step (months) |
| `--output` | `walk_forward_report.html` | Output HTML |
| `--summary` | optional | Versioned JSON with resolved settings, UTC window boundaries and metrics |

Pass the same strategy and simulation flags to `run` and `walk-forward` to evaluate the same setup across independent windows.

```bash
qbt run --input data/sample_btc_1h.csv --strategy DCA --capital 1800 \
  --order-amount 10 --daily-limit 10 --output full.html
qbt walk-forward --input data/sample_btc_1h.csv --strategy DCA --capital 1800 \
  --order-amount 10 --daily-limit 10 --train 1 --test 1 --step 1 \
  --output windows.html --summary windows.json
```

Each window starts with fresh capital and budget. Strategy indicators are warmed by observing the preceding train window's bars, but orders, account state and reported metrics cover only the test window. Signals from train bars, including the final train bar, cannot execute. DCA intervals remain relative to the start of the test window. In this example, each test starts with 1,800 in cash and a 10-unit buy cap per UTC execution day. `walk-forward` also accepts `--dca-interval`, `--dca-amount`, `--dip-lookback`, `--dip-percent`, `--fee`, `--slippage`, `--risk-free`, `--min-notional`, and `--limit-includes-fees` with the same meanings and defaults as `run`. Use `--summary` to record the resolved strategy, capital, fees, slippage, and budget under `spec`.

One walk-forward month is 30 days of consecutive bars at the selected timeframe (720 bars at `1h`, or 30 bars at `1d`). The history offset precedes the first test bar. A step shorter than the test length produces overlapping windows. The JSON summary records the arithmetic mean of independent window returns as a fraction and the first and last included UTC bars for each test.

Without `--optimize`, each window evaluates the same fixed parameters. To choose parameters independently per window, pass a built-in strategy and a search specification with the same strategy:

```bash
qbt walk-forward --input data/sample_btc_1h.csv --strategy MomentumSMA \
  --train 1 --test 1 --step 1 --optimize search.json \
  --summary optimized.json --save-manifest optimized-manifest.json --output optimized.html
qbt replay --input data/sample_btc_1h.csv --manifest optimized-manifest.json \
  --summary replay.json --output replay.html
```

The search file uses the `qbt search` schema, without `config` or `budget`: set those with the walk-forward flags, and use the strategy flags (such as `--dca-interval`) or `--param id=value` to override fixed strategy parameters. A CLI override cannot also be a search dimension. Standalone `qbt search` uses the spec timeframe for strategy sizing and validation; scores from older non-hourly searches may change. Every trial sees only that fold's train bars. Its winner is frozen before evaluating the test bars; the existing warm-up and fresh test account rules still apply. The optimized summary stores every candidate's train score and the winner in each fold; the HTML shows the selected parameters. If no candidate has a defined objective in a fold, the command fails instead of choosing arbitrarily. `--save-manifest` works for fixed and optimized window runs, and replay uses the same dataset and executable checks as a single run.

### `report`

Save the report data with `run --report-data`, then regenerate the HTML
without simulation or access to the original dataset.

```bash
qbt run --input data/sample_btc_1h.csv --strategy DCA \
  --report-data results.qbt.json --output first.html
qbt report --input results.qbt.json --output second.html
```

Use `--strategy all` in the first command to save a comparison report with
its equity chart and both benchmarks. A full-run `qbt replay` also
accepts `--report-data`. The versioned report-data file contains the displayed
portfolio metrics and the equity series used by the comparison chart. It is
self-contained. Portfolio summaries, equity exports,
walk-forward summaries and replay manifests serve separate purposes.
If you have a full-run manifest and its original dataset and binary, run
`qbt replay --manifest experiment.json --input data/sample_btc_1h.csv --report-data results.qbt.json`
to create the report data.

### `strategies`

List available strategies. Use `--verbose` for parameter details.

## Rule documents

### Define a named buy rule

In the workspace, select the user-defined bar rule, set its name, revision, condition and buy amount, then select or upload hourly data. **Edit a copy** opens the original definition for editing. Increase its revision when changing the amount or condition. **Repeat exactly** uses the definition frozen in the original run.

For the CLI, copy `examples/close-above-open.json` and edit its four fields:

```json
{"name":"CloseAboveOpen","revision":1,"buy_when":"close_above_open","amount":100}
```

Use a positive integer revision, a positive quote-currency amount and a name starting with an ASCII letter (up to 64 letters, digits or underscores). The two conditions are `close_above_open` and `close_below_open`. Each matching bar schedules one buy at the following open. A flat bar holds and the last bar cannot fill a new signal.

```sh
qbt run --strategy @examples/close-above-open.json --input data/bar-rule-hourly.csv \
  --fee 0 --slippage 0 --ledger orders.csv --save-manifest run.json
qbt replay --manifest run.json --input data/bar-rule-hourly.csv --ledger repeated.csv
```

The sample's 00:00 UTC close of 12 exceeds its open of 10. At 01:00 the order buys 5 units at 20. Changing the amount to 200 buys 10 units with the same settings. The manifest embeds the complete versioned definition, so replay needs only the dataset and matching QBT executable. To validate without simulating, use `--manifest-only --save-manifest validation.json` with a new output path. Use the same `--strategy @file.json` selection with `qbt walk-forward` on a longer dataset. Train bars warm indicator state; each test window has an independent account and only test-window signals can place orders.

### Indicator-based rules

The SMA-cross example buys 100 in quote currency when the close exceeds its 20-bar simple moving average. It sells the entire position when the close falls below that average. Its `single` position policy permits one open position. Use `accumulate` to allow repeated buys. [View the SMA-cross rule](examples/rules/sma-cross.json).

```sh
qbt run --strategy @examples/rules/sma-cross.json --input data/sample_btc_1h.csv \
  --ledger orders.csv --save-manifest run.json
qbt replay --manifest run.json --input data/sample_btc_1h.csv --ledger replay.csv
qbt walk-forward --strategy @examples/rules/sma-cross.json --input data/sample_btc_1h.csv \
  --train 1 --test 1 --step 1 --summary windows.json
```

On each closed bar, every indicator updates from its own source field (the close by default). Each occurrence has independent state and updates even when its branch is skipped. A field offset counts bars back from the current bar. An offset beyond the available history, an indicator warming up, division by zero, or a non-finite result gives a missing number. Arithmetic propagates missing numbers. Any comparison involving one is false. The `and`, `or`, and `not` operators combine the resulting booleans.

A true `exit.when` with an open position schedules a full sale at the next open. Otherwise, a true `entry.when` schedules a buy of `entry.amount`. If neither applies, the strategy holds. Replay reads the document embedded in the manifest, so the original rule file can be moved or deleted.

## Monetization (planned)

- **Free:** open-source core engine, basic strategies, HTML reports.
- **Pro (planned):** additional strategy library, scheduled/automated report generation,
  multi-symbol portfolio backtests, priority support.

## License

Released under the MIT License. See `LICENSE`.
