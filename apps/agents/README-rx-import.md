# RX-01 private funding import

Run locally with the Python standard library (3.11+). The importer reads a private
JSON bundle assembled from authorized saved wallet transaction pages. It never
fetches data. The synthetic bundle in `tests/test_rx_import.py::sample` is a
complete executable example.

```sh
python -m unittest discover -s apps/agents/tests -p test_rx_import.py -v
python -m apps.agents.rx_import "$PRIVATE_DIR/history.json" "$PRIVATE_DIR/run-01"
```

Keep inputs and outputs on a private volume outside the checkout. Use a fresh
output directory each time. The CLI requests mode 0700 on POSIX. On Windows,
use a directory with a private ACL. Do not upload logs, manifests or exports.

## Bundle contract

The root object has these fields.

| Field | Meaning |
| --- | --- |
| schema | `rx-import-v1` |
| start, cutoff | Inclusive ledger creation window. UTC ISO timestamps ending in Z, seconds and optionally 1–6 fractional digits. Settlement after cutoff is excluded. |
| accounts | Distinct numeric subaccount IDs, including every participating side of internal transfers. |
| opening | Consolidated native balances just before start, keyed by currency. Use an empty object when starting from inception. Include locked units once. |
| windows | One or more overlapping intervals per account covering start through cutoff. Adjacent windows must share the boundary instant. Use an independently verified empty interval for pre-creation coverage. |
| statements | Optional monthly control totals, each with month (YYYY-MM UTC), kind, currency and unsigned amount. Use actual source debits including direct app purchases. Supply explicit zeroes for verified zero months. |

Each window has `account`, `start`, `end`, `expected_count` and `pages`.
Count distinct transaction IDs across **all** statuses by creation time for
that account and interval. Obtain this control independently from a statement
or by verifying narrower subwindows. A short page or a complete flag cannot
prove coverage. Never derive the control just from the pages under test. An
incorrect independent count can still conceal omitted records.

Each page contains the input `cursor` (empty for the first page), saved `data`
array and `metadata.next_cursor` (empty for the last page). Include an explicit
empty page for a verified zero window. Overlap is deduplicated by account and
transaction ID. Conflicting normalized records fail validation. Use one
consistent snapshot, including final transaction statuses.

Use transaction fields `id`, `created_date`, `processed_date` (required for
completed events), `status`, `type`, optional `order_id`, `source` and
`destination`. Legs contain `account.type`, `amount`, `currency` and optionally
both `fee` and `fee_currency`. Use unsigned decimal strings with at most 24
integer and 24 fractional digits, never floats. Fees remain separate evidence.
Do not add fees again to a gross source debit.

- A buy or receipt from revolut to revolut_x contributes the original EUR
  source amount once. A direct buy is linked by that same ledger record.
  Subsequent purchases from a funded revolut_x balance are trades.
- A receipt from external_crypto contributes native source units. A send to
  external_crypto or revolut withdraws native source units.
- For transfers inside the scope, annotate both rows with the same verified
  `transfer_id` and matching revolut_x legs. A paired send and receive have no
  external effect. Do not guess links by proximity.
- Rewards have a destination only. Stake and un_stake use revolut_x legs.
  Cancelled, failed, reverted, pending and late settlements remain excluded.
  Unknown completed classifications block import.

## Outputs and handoff

The private `ledger.jsonl` retains event provenance, statuses, normalized
legs and classifications. The private `reconciliation.jsonl` groups by UTC
settlement month, kind and currency. Residual means observed minus statement.
Null means unverified. Missing controls never constitute independent proof.
Exit 3 means a mismatch, with the audit saved and funding withheld. Exit 2
means validation or I/O failed. Discard partial files after any failure.

Only after exit 0, read `funding.jsonl` through a clock-gated iterator.
Each line contains exactly the following fields.

```json
{"available_at":"2024-01-01T00:00:00.000000Z","kind":"deposit","currency":"EUR","amount":"2.5"}
```

Kinds are opening, deposit and withdrawal. Amounts are positive. Subtract
withdrawals. Opening units become available at start. Other rows use settlement
time. Pass only events available at the current decision to the strategy.
Never provide the iterator, file, future counts or actual ledger to a policy.
Reconcile unresolved monthly controls privately before claiming verified results.
