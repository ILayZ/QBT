# RX-03 · Offline EUR market fixtures

From the repository root, run the golden cases and compare two audit runs:

```sh
python -m unittest apps.agents.tests.test_lab_rx_market -v
audit_dir=$(mktemp -d)
for run in 1 2; do
  python -m apps.agents.lab_rx_market \
    --market apps/agents/examples/agent-lab/rx-market-synthetic.json \
    --inventory apps/agents/examples/agent-lab/rx-market-inventory-synthetic.json \
    --out "$audit_dir/coverage-$run.json"
done
cmp "$audit_dir/coverage-1.json" "$audit_dir/coverage-2.json"
```

Use authorized data only and keep all private inputs and reports outside the checkout.
The CLI creates a new local report and refuses to overwrite an existing file.
Pin the market SHA-256 with `--expected-market-sha256` for repeated scoring.
The market fingerprint includes the cost table, and the report also fingerprints the
inventory and each input series. The included schedules and prices are synthetic.

## Market contract

`qbt.rx.market.v1` contains `series` and `schedules`. Use canonical uppercase
asset codes from RX-01. Every series identifies its pair as quote units per base unit
and declares source, venue, license, price precision, cadence in seconds, listing,
optional delisting, and known outage intervals. Use UTC Z timestamps and exact
decimal strings. Listing and outage starts are inclusive and their ends exclusive.
Supply ordered, unique observations and monotonic publication timestamps.
Each row has `at` for observation time and `available` for its first usable time,
with `mid` and either both `bid` and `ask` or nulls.
For `hourly_close`, use the bar end as `at`; shift start-labeled closed bars
forward one hour when adapting the offline #446 dataset. For `hourly_open`, use
the actual hourly open. Use `snapshot` for irregular timestamps with an explicit
validity cadence. Cached observations expire at the next cadence boundary and
are rejected across outages. Each leg also has a configurable maximum age
(default one hour). A delayed observation never extends the observation's lifetime.

`MarketData.quote(asset, at)` implements the RX-02 EUR mark callback. It returns
the mid and oldest leg's observation timestamp when every leg is causal, or
`None` if a mark is unavailable. Use `mark` for provenance and exact/proxy
classification. Direct historical series precede historical crosses, then proxies.
Within each class, prefer the freshest path and break ties deterministically.
USD/EUR may be quoted directly or inverted from EUR/USD. Crosses use one asset
leg and one direct or inverted fiat leg with independent timestamps.
`opening` requires an exact venue open at the requested time and uses same-venue
historical FX for crosses. Opening observations never enter `mark`.
Pass an eligible fill timestamp produced by the RX-02 clock to `opening` or
`trade`; the market adapter has no access to the decision or reservation clock.

## Execution schedules

Each version identifies the venue and pair, effective time, publication time,
optional exclusive expiry, and whether its rates are historical or assumed.
Enter only evidence effective and available on the stated dates. A historical
row outranks an assumed row where both apply, then later effective and
publication times take priority. Missing schedules and venue rejects produce
explicit statuses. Minimum quote notional uses the side quote before incremental
costs and quantity rounds down to the lot step. Maker and taker are explicit
fee inputs. The estimate assumes a fill at the priced open with no queue or
market-depth model. Feed simulated fills to the accounting layer with their fee
currency and net units or EUR cash movement, counting the fee once.

`trade` models a buy against a EUR budget or a sell against a base-inventory cap.
Cost scenarios scale simulated fees, assumed half-spread, slippage and
incremental FX bps by zero, one or two. When the main quote supplies bid/ask,
its spread is embedded and preserved. On a cross, use FX bid/ask when provided
and record additional conversion cost separately. Enter FX bps inclusive of
assumed FX spread for mid-only FX and exclusive of observed spread for bid/ask FX.
Unknown fee or sizing constraints should be represented by an absent schedule.

## Coverage audit

`qbt.rx.market.inventory.v1` lists every ever-held asset, including delisted
and staking assets. Declare `full_execution` for each asset that needs an open
in the simultaneous full-cohort audit. Supply ordered candidate timestamps
and label each asset position `none`, `dust` or `material` at each time using
private accounting data. Classify materiality upstream even when a mark is
missing. Set `matched_funded` only at eligible funded candidate times from the
shared clock and funding schedule.

`qbt.rx.market.coverage.v1` records per-asset time rows, dataset provenance,
exact/proxy/missing counts and unpriced material positions. Scan the per-asset
execution status to find when each full-history allocation can leave cash.
`eligible_full` records simultaneous dates for declared full-cohort instruments
with priced material holdings. `eligible_matched_btc` records funded direct
BTC/EUR opens with usable venue rules. These are market-eligibility grids.
Per-order quantity, minimum notional, available balances and cutoff still
apply when scoring. The audit classifies supplied data and inventory declarations.
Account completeness and reconciliation remain upstream responsibilities.
