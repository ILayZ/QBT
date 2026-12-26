# Agent Lab read-only cost and net-value estimate (RES-06)

This is the first **offline, collector-journal-only** component of [RES-06](https://github.com/ILayZ/QBT/issues/374).
It does not modify the model gateway, collector, registered experiments, or
durable budget. No model or market-data service is called. No result authorizes
trading, changed routing, or promotion.

Use a separately authorized, already available collector journal, or a fresh
synthetic fixture. **Do not open a sealed holdout** to compute this diagnostic.

```sh
python -m apps.agents.lab_cost --journal capture.sqlite3 --quote-currency USD > lab-cost.json
```

The operator must assert the quote currency used for the comparator's cash,
equity, contributions, prices, and fees. The report records that assertion,
not a verified foreign-exchange rate. For any currency other than USD it
reports gross paired differences in quote units but refuses to subtract
USD costs. No FX normalization is attempted.

## Accounting and comparison

- The report opens a single read-only SQLite snapshot. It validates the
  existing registration and capture chain, collector identity, configured
  reservation, sequence, request digest, token-price arithmetic, and each
  captured receipt's proposal, timestamp, cost rounding, and record hash.
  This detects inconsistent evidence; it does not prove that the local file
  is authentic, complete across different experiments or tamper-resistant.
- Attempt records retain only bounded identifiers, counters, state/failure,
  reservation, and elapsed receipt time (wall-clock from reservation to
  the terminal timestamp before database commit, not a pure network latency). There are no raw prompts,
  credentials, or model answers. Cached/reasoning token detail was not
  recorded by the historical collector and is explicitly unknown.
- The configured historical token prices are identified by their configuration
  digest. Captured receipts are **estimated**, not billed: the old collector
  did not retain the OpenRouter billed cost even after validation. The report
  retains exact nano-USD estimates and separately shows the forward export's
  reported cost, rounded upward to units of 10 nano-USD per capture.
- Failed or unsettled calls are **unknown**, never free, even when a rejected
  response happens to contain token counts. The report exposes their reservation
  amounts but does not claim that those are verified maximum exposure after a
  provider error or overage. Partial known estimated spend is distinguished from
  total estimated spend; total and per-attempt/proposal estimates are omitted
  when any spend is unknown. A captured proposal is not an executed trade.
- Exactly one attempted call per slot is supported by this collector version;
  duplicate slots or request digests fail, and retries/shared calls cannot
  silently multiply attributed costs. A separate generic multi-request gateway
  report and billed reconciliation are still needed for those use cases.
- Gross PnL uses final marked-to-market equity minus the common external cash
  contributions and initial cash, and is not divided by baseline PnL, which
  might be zero or negative. Once all registered slots have been captured, the
  existing comparator is recomputed from those verified records using its
  original one-bar action delay and per-window boundary resets. The whole-window
  estimate is agent PnL minus baseline PnL minus known estimated AI cost, for
  both deterministic baselines. Trading fees and slippage are already in
  equity; they are displayed, not deducted a second time. Infrastructure cost
  is explicitly absent. An incomplete journal produces a cost summary but no
  net comparison. This is descriptive and not an independent holdout result.
- Unknown billed spend, cost estimates, and unsupported FX retain separate
  fields. Monetary totals use Decimal; per-call/proposal averages are rounded
  to 12 decimal places. No IEEE float arithmetic is used for money.

## Illustrative arithmetic only

With equal starting cash and contributions, suppose the agent's marked PnL
(after trading fees) is USD 12, the deterministic baseline's PnL is USD 10,
and the estimated AI cost is USD 3. Incremental gross value is USD 2, but
incremental net value is **USD −1**. If the USD 3 is unknown or the quote
currency is not USD, no net estimate should be shown.

The historical capture export continues to work unchanged. The new report is
a separate versioned JSON artifact; no existing journal migration or mutation
is required. The synthetic tests exercise positive gross/negative net,
zero token cost, failure/unknown spend, reservation after interruption, false
receipt identities, missing receipts, currency mismatch, and read-only CLI
execution. Broader runtime attribution, independent billed receipts,
multi-currency FX, and shared/retried calls remain open under RES-06.
