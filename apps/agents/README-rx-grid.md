# RX-06 · SUI/EUR spot grid

Run from the repository root with Python 3.12. The included fixtures contain synthetic data.

```sh
python -m unittest apps.agents.tests.test_lab_rx_grid -v
examples=apps/agents/examples/agent-lab
out=$(mktemp -d)
for run in 1 2; do
  python -m apps.agents.lab_rx_grid simulate \
    --policy "$examples/rx-grid-policy-synthetic.json" \
    --schedule "$examples/rx-grid-schedule-synthetic.json" \
    --feed "$examples/rx-grid-feed-synthetic.json" \
    --funding "$examples/rx-grid-funding-synthetic.json" \
    --out "$out/grid-$run.json"
done
cmp "$out/grid-1.json" "$out/grid-2.json"
python -m apps.agents.lab_rx_grid diagnose \
  --orders "$examples/rx-grid-orders-synthetic.json" \
  --out "$out/observed.json"
```

Keep authorized private inputs and reports outside the checkout. The offline CLI
creates owner-only reports outside the checkout, refuses overwrite and prints a
generic error on invalid inputs. Save input SHA-256 digests and the code revision
in the private run manifest. Use `--expected-policy-sha256` to enforce the policy pin.

## Observed orders

`qbt.rx.grid.observed.v1` accepts SUI/EUR order attempts with a stable order
ID, attempt time, side, requested price/quantity, status, explicit
`immediate_match` classification and zero or more fills. Adapt locally recorded
venue errors upstream. Each fill needs a unique ID, time, quantity and
`fees` as amounts by native currency. A null fee list means unknown and an
empty list attests to zero fees. Rejected orders cannot carry fills.

`qbt.rx.grid.diagnostics.v1` joins consecutive same-side, same-price and
same-quantity attempts within the configured maximum time gap. A burst needs
at least two explicit immediate-match rejections. An accepted order can be
open, filled or later cancelled. Partial means positive executed quantity
below requested quantity, including cancelled orders. Review unknown fees
alongside the known fee totals. The report supplies no bot attribution or
deduced causal link between adjacent attempts.

## Frozen policy and data

- `qbt.rx.grid.policy.v1` stores the bounds, equal level spacing, base
  quantity per level, price tick, initial EUR inventory fraction, latency,
  retry budget, backoff, maximum quote age, consecutive-rejection circuit
  breaker and fixed bar half-spread. Set `training_proxy` and give a training
  source and cutoff when original settings are missing. Use
  `verified_settings` only with documented original settings. Freeze the
  policy before the first eligible replay. Both inputs produce simulated
  results. There is no automatic recentering.
- `qbt.rx.grid.funding.v1` wraps the RX-01 funding-only rows and RX-02 window
  metadata. Both policies use the same normalized EUR credits/debits
  including prelisting cash. Non-EUR rows require the RX-03 market fixture
  via `--funding-market` so conversion uses a causal mark. Missing marks
  fail closed. Common in-kind sleeves are outside this EUR-normalized runner.
- The schedule is a single RX-03 execution-schedule object for the feed's
  SUI/EUR venue covering the entire replay. It supplies lot size, minimum
  notional, maker/taker fees, fee currency and taker slippage. Fee and
  taker-slippage multipliers use RX-03's zero, base and stress cases.
  Quoted bid/ask already includes spread. The bar half-spread is a frozen
  input to synthetic opening quotes and stays fixed between cost cases.
- `qbt.rx.grid.feed.v1` describes instrument venue, source, venue/proxy
  classification, listing and optional delisting. In `trades` mode include
  quotes with bid, ask, publication `at` and `observed_at`, and trades with
  `at`, aggressor, price and executed quantity. Keep rows chronological,
  preserving input order at equal times. Set trade `at` to its causal replay
  timestamp. For `bars`, enter ordered nonoverlapping OHLC bars with start,
  end and a predeclared upper cap `max_fill_units` shared across both sides.
  Bars become visible at end. Opening quotes use only the bar's open.

## Execution and interpretation

Settle equal-time external credits, then debits, before trading. Orders
reserve free cash or units including fees. A withdrawal releases reservations
as needed and a shortfall makes that account unavailable. Both policies use
identical eligible quotes and rounded taker lot rules. Their initial purchase
executes at the first qualifying fresh quote observable after the fixed
latency. The grid targets its frozen fraction of free EUR, then deploys new
funding as grid cash. Passive targets all free EUR, including later receipts.
Bid/ask taker buys assume available depth for the rounded amount. The replay
uses a quote-event clock for latency or successive bar opens when only OHLC
exists, with the RX-02 settlement clock and snapshot cutoff.

Each quote proposes a fixed-size buy below mid and a sell above mid, at
unoccupied levels, nearest first when balances constrain placement. Buys
round down and sells round up. A crossing submission is rejected without a
fill or fee and releases its reservation. Retries wait for a fresh quote
after backoff, reprice on the passive side of the book, and re-enter with a new
arrival and priority. The per-level budget counts additional attempts, and
its exhaustion disables the level for the run. The consecutive rejection
threshold cancels all orders and halts the grid. A price outside the grid or
delisting also cancels orders and halts the grid, retaining inventory.

Trade replay allocates one print's volume across eligible resting orders by
price and acceptance sequence. An order must be accepted strictly before
the print. Use strict trade-through as the main case and at-limit prints as a
sensitivity that assumes there was no volume queued ahead. The latter requires
a trade print, even at the limit. Quote touches alone never fill an order.

Bar maker scenarios use strict penetration at either extreme and only
orders accepted before the bar opened. Compare zero maker fills with
low-first and high-first traversal, both subject to the same shared cap.
An eligible order can execute on the path to an extreme beyond the boundary
before the grid halts. A gap opening outside stops immediately. The no-fill
scenario applies the range stop as well. These are explicit ambiguity
scenarios, and their observed result range is not a statistical interval or
an exhaustive bound over unobserved market paths. No maker queue position,
intrabar latency or true bar fill volume can be recovered from OHLC.

`qbt.rx.grid.report.v1` reports common eligible quotes, terminal causal mid,
stop reason, grid and passive holdings, prelisting EUR, idle cash, native
fees and a ledger for each sensitivity. FIFO matched maker buys and sells
contribute realized spread. Sales of initial inventory and remaining
cost basis contribute inventory P&L. Recorded fees and taker slippage reduce
the P&L bridge, and the bid/ask spread is reflected in the entry basis.
A missing or stale required terminal mark withholds wealth and excess.
No terminal liquidation is inferred.

The golden tape starts with EUR 121.20. Strict crossing leaves the grid with
EUR 53.60 and 7 SUI at EUR 11, for EUR 130.60, versus EUR 132.00 passive. A print
at EUR 8 can fill 2 additional SUI under at-limit sensitivity, giving EUR
136.60. The observed fixture has two immediate-match rejections in one burst
before a partial fill, EUR 0.01 in known fees and one fill with unknown fees.
