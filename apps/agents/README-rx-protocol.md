# RX-02 · EUR replay v1

The [frozen specification](examples/agent-lab/rx-protocol.json) and
[reference checks](lab_rx_protocol.py) define #454. From the repository root run

```sh
python -m unittest apps.agents.tests.test_lab_rx_protocol -v
```

The SHA-256 pin covers the LF-normalized config. Changes require a new version
and review before scoring. The repository contains synthetic examples only.
Keep all inputs, source metadata, timestamps, account totals, paths, input
digests, checkpoints and run reports private outside the checkout. Before any
score, freeze the code revision, config digest, data and price fingerprints,
selected execution schedule, cost table, feature definitions and model versions
in the private run manifest. Reject mismatches on replay.

## Funding and boundaries

Call `prepare` with the earliest verified ledger timestamp, original balance
metadata and RX-01 funding-only rows. Use the exact UTC balance timestamp on
the configured date including fractional seconds. Never substitute midnight
or a later fetch. Both window endpoints are inclusive. Opening inventory must
be declared at the start. Reject unknown material opening balances. Each row
has only `available_at` (UTC Z), `kind` (opening/deposit/withdrawal),
`currency` and `amount` (positive decimal string). Preserve equal-time rows.
The importer handles duplicates, reversals, direct buys and internal transfers.

Apply settled external receipts once. Convert native flows at the latest
known EUR mid at settlement with each leg no older than one hour. Retain
units for a second run in which every simulated policy holds the same
non-EUR receipts untouched in a separate sleeve, deducting corresponding
native withdrawals. Mark this sleeve in total wealth. Actual always retains
its observed transactions. EUR equivalence is a capital normalization
assumption, with no synthetic conversion charge. Debit withdrawals before
new spending. A shortfall makes that policy unavailable, with no cash injection.

## Execution

1. At each UTC boundary mark existing positions and record pre-flow NAV.
   Apply openings, settled credits then debits, unlocks and reservations.
   Execute previously committed orders from reserved units only. A receipt
   at that boundary cannot finance an existing order. Count each fee once.
2. Expose only settled history, completed bars and available inventory to
   the policy. Never expose the full Window, future funding, Actual actions
   or subsequent execution outcomes. Use the first tradable hourly open
   strictly after the decision. A receipt at 10:17 may fund an 11:00 buy
   on receipt. One at 11:00 first trades at 12:00. No price interpolation.
3. Daily budgets form at 00:00 UTC. In matched BTC tests reserve the lesser
   of free EUR and the configured cap including fees. Carry unspent cash at
   zero interest. No overlapping allocations, borrowing, selling short or
   spending frozen balances. If an order is below minimum keep cash and log
   the skip. Never spend the same reserved amount twice.
4. For matched policies, slot 0 defers. A midnight observation applies at
   01:00 and can first fill at 02:00. At 02:00 force any remaining tranche
   for the 03:00 open, subject to venue constraints. Actions allocate a
   fraction of the remaining budget in [0,1]. Include an always-buy control
   with the same lag and a native daily DCA control filling at 01:00.
   Release any unfilled reservation at expiry. No fills after cutoff.
5. Keep residual cash, dust and staked units in final marked wealth.
   Report executable liquidation separately, including fees and liquidity.
   Flag locked units separately and withhold full liquidation if infeasible.

## Panels and inference

Unlike #443's regular BTC/USD funding, full history uses irregular EUR flows,
all held assets and observed sales in Actual. Do not edit RL-01. Use #75
and #263 pre-flow valuations to separate price gaps from contributions.
Primary wealth is EUR cash plus all units at common causal mid marks.
Subtract signed flows including openings for net P&L. Report pairwise EUR
excess only for identical windows, flows, funding mode and cost scenario.

* Full history keeps each unlisted leg's allocation in cash until eligible.
* Common restart begins at the first simultaneous eligible decision.
  Give each simulated policy the same cumulative net EUR funding strictly
  before restart as cash, then apply subsequent flows once. In sleeve mode
  retain the common native inventory. Exclude Actual from restart rankings.
* Matched BTC compares identical funded dates, eligible bars, tranche caps,
  action limits and latency. Restart each OOS fold with equal net endowment.
  Do not drop missed opportunities after observing performance. Withhold
  comparisons on incompatible LLM recordings or divergent funded schedules.

Use consecutive configured UTC edges as half-open intervals. Train on the
first, validate on the next, test on the third. Expand training one interval
per fold, moving validation and test one interval forward until edges run
out. Historical market training may precede funding. Do not train on later
cash flows. Score all registered seeds, label incomplete folds inconclusive
and leave the partial final day out of OOS tests only. Never pool rankings
across unlike panels.

Apply cost multipliers to simulated fee, half-spread and slippage assumptions
on mid prices. With executable quotes retain embedded spread and scale only
incremental costs. Actual costs remain observed throughout. Report compute
cost separately. Pin RX-03 venue parameters before scoring. Label proxies.
Reject stale or missing required marks, unreconciled funding, unexplained
balance gaps above the configured EUR tolerance, and unknown material costs
for cost-dependent conclusions. Report unavailable rows and reasons.
RX-03 through RX-10 implement market coverage, accounting, policies and scoring.
