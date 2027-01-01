# RX-04 · Observed Actual NAV

Run the offline synthetic tests from the repository root.

```sh
python -m unittest apps.agents.tests.test_lab_rx_actual apps.agents.tests.test_lab_rx_market \
  apps.agents.tests.test_lab_rx_protocol apps.agents.tests.test_rx_import -v
```

[The synthetic test suite](tests/test_lab_rx_actual.py) supplies executable
examples of the private evidence shape, including a partial fill, cancelled
remainder, rejection, embedded base fee, separate EUR fee and staking unlock.

For an authorized local replay, use an RX-01 bundle and the corresponding
snapshot and evidence. Keep all input and output files outside the checkout.
The CLI creates a new report with POSIX mode 0600. It returns 2 on invalid
inputs or unavailable paths and 3 when the audit is saved but the Actual value
remains unverified. Keep the report, input fingerprints and paths private.

```sh
python -m apps.agents.lab_rx_actual \
  --bundle "$PRIVATE_DIR/history.json" --evidence "$PRIVATE_DIR/actual-evidence.json" \
  --market "$PRIVATE_DIR/market.json" --out "$PRIVATE_DIR/actual-report.json" \
  --expected-market-sha256 "$EXPECTED_MARKET_SHA256"
```

## Input evidence

The replay normalizes the original [RX-01 bundle](README-rx-import.md) independently
and refuses mismatching statement controls. The exact snapshot timestamp must
match both the bundle's inclusive cutoff and the frozen RX-02 snapshot day.
The price fixture uses [RX-03](README-rx-market.md) and its causal EUR marks.

| Field in `qbt.rx.actual.evidence.v1` | Required evidence |
| --- | --- |
| `schema` | The string `qbt.rx.actual.evidence.v1`. |
| `balance_metadata.timestamp` | Exact UTC timestamp on the frozen snapshot date. |
| `balances` | Complete snapshot native totals, including reserved and staked units once. |
| `opening_buckets` | Optional asset-to-bucket mapping for the declared RX-01 opening holdings. Unspecified holdings open as available. Known opening units carry unknown acquisition basis. |
| `unit_tolerances` | Optional asset-to-absolute-unit rounding tolerances for diagnostics. The frozen EUR tolerance caps aggregate absolute gaps independently of this annotation. |
| `dust_thresholds` | Optional asset-to-unit dust limits supported by observed account evidence. Small balances stay in all totals and NAV calculations. |
| `movements` | Optional list keyed by RX-01 `account` and `id`. `source_fee` and `destination_fee` use `included`, `separate`, `unknown` or `none`. Use `debit_bucket: reserved` when a settled movement debits a reservation, and `unlock_at` on an unstake with documented delayed availability. |
| `orders` | Optional list of observed `id`, `side`, `base`, `quote`, base `quantity`, `status` and `fills`. Status is `open`, `filled`, `cancelled` or `rejected`. Each fill includes `id`, execution `at`, `base_units`, `quote_units` and the matching settled `movement` with `account` and `id`. |
| `reservations` | Optional documented bucket movements with `order`, `at`, `asset`, `amount` and `action` of `reserve` or `release`. An active order may only spend or release its own reservation. Rejections cannot reserve. |
| `source_marks` | Optional asset-keyed snapshot prices with `price`, quote currency `quote`, observed `at` and `available_at`. Each source mark uses causal FX mid at its observation timestamp. |

Use positive decimal strings for quantities and UTC timestamps ending in Z.
For an included fee, the wallet movement already contains the debit or net
credit. A separately paid fee requires explicit evidence and debits its observed
asset once. Fee fields with unknown treatment are reported as unknown. For a
zero-fee trade, explicitly mark both legs `none`. Record separately settled fees
on their distinct movements, including fees associated with paired transfers.
An unstake without a delayed-release timestamp moves to available at settlement.
Opening buckets and a reservation feed must reflect observed amounts and time.

## Output and timing

`qbt.rx.actual.v1` has the private event history, ending buckets, order-to-ledger
gross/net residuals, fee coverage, native balance residuals and EUR bridge.
Wallet settlements change holdings once. Order and fill records retain execution
times for diagnostics and preserve unfilled quantities. Include the observed
order diagnostics only where their fills have settled within the replay cutoff.
At equal settlement timestamps, apply unlocks and reservations, credits before
withdrawals, then releases. Consolidated paired transfers preserve total units
and report the time difference between both legs. Unexplained negative buckets
or missing required marks block verified Actual NAV. A material absolute
gross-to-net discrepancy between linked fills and settled movements also
blocks verification. Missing order or fill evidence is reported separately.

The bridge attributes the opening value, signed external funding, observed
trade and settlement effects, causal revaluations, known fees, and rewards.
An embedded fee contributes to the cost bucket without changing wallet units a
second time. Unknown fees leave cost attribution incomplete. The common-mark
ending NAV and the ending holdings valued at source marks converted at FX mid
are reported separately. Missing source marks leave the comparison unavailable.

`nav` records start, UTC day boundaries and the exact cutoff. `flow_nav` gives
the pre-flow NAV, signed EUR flow, and immediate post-flow value for #75, plus
settled NAV after any concurrent direct buy, conversion or fee. The ledger,
snapshot and value bridge belong to the Actual run only. Policies consume
the separate RX-01 funding stream through RX-02.
