# RX-05 core policy replay

Run the offline simulator from the repository root with RX-01 funding-only rows and an
RX-03 market fixture. Inputs and outputs belong in a private directory outside the
checkout. The command creates a new report with mode `0600`.

```sh
python -m apps.agents.lab_rx_policies \
  --funding "$RX_PRIVATE/funding.json" \
  --market "$RX_PRIVATE/market.json" \
  --schedule "$RX_PRIVATE/schedule.json" \
  --out "$RX_PRIVATE/core-policies.json"
```

The funding file contains `earliest_event`, `cutoff` and `flows`. Use the verified
window endpoints from RX-02 and pass only the normalized external-funding stream.
The CLI accepts `--expected-market-sha256`, `--scenario zero|base|stress` and
`--funding-mode eur-equivalent|common-in-kind`. In-kind mode holds non-EUR flows
untouched in an independent sleeve for every policy. A funding shortfall makes
the affected policy unavailable.

## Recurring evidence

The `qbt.rx.recurring-schedule.v1` file contains `schema`, `revisions` and `history`.

- Each revision contains UTC `effective_at` and `known_at`, an `evidence` description,
  and a complete list of `legs`. Each leg has `asset`, a positive decimal-string
  `daily_eur` including fees, and `weekdays` from Monday 0 through Sunday 6.
  Enter an empty leg list for a pause. A new complete revision can add or remove
  legs or change cadence and budgets. At midnight use the latest effective
  revision already known, including its provenance in the opportunities.
- Each historical row contains UTC `at`, `asset`, `budget_eur`, `kind`,
  `status` and `evidence`. Supply the dated intended opportunities from
  authorized settings or a documented recurring pattern, including dates for missed
  opportunities. A `recurring` row has status `scheduled` or `missed`. Manual and
  grid rows are ignored. Record the source, inference method and rationale in the
  evidence field when the schedule is inferred. A missing historical schedule
  is reported as unavailable. Historical opportunities are simulated at their
  recorded clock and kept separate from frozen Current DCA, which reads revisions.
  Observed trading fills and discretionary trades are unnecessary for either mode.

When cash is scarce, each simultaneous eligible leg gets a deterministic
proportional share of the free balance. An order reserves cash before its
execution open. Later receipts can reserve additional cash for that same open
only if they arrive strictly before it. Withdrawals use free cash.

## Report

The `qbt.rx.core-policies.v1` report retains each order, market and fee evidence,
funding checkpoints, units by asset, fees by currency, FX cost, and residual EUR
cash. The EUR cash field reported as cash drag is the amount uninvested at cutoff.
Cash earns zero. BTC on receipt retries at the next hourly open while cash remains.
Standalone daily BTC uses the frozen EUR 5 cap at 00:00 UTC. The 70/30 policy
earmarks each contribution's share, retries residuals by leg, and makes no sales.
Its separately labeled monthly sensitivity sells the marked excess allocation and
reinvests net proceeds at the next open, recording both fills and costs.

The matched comparison uses the same planned total budget and 00:00 UTC
decisions for Current DCA and BTC-only DCA. BTC legs require a direct BTC/EUR
venue open and a valid cost schedule. The report retains unfunded decisions,
skips and dust. Diverging funded caps, missing executable coverage and unavailable
policies withhold the excess value. Full Current DCA uses the normal RX-03 routing.

Staking is off in all baseline rows. Supply `--staking` for the separately labeled
Current DCA sensitivity with a `qbt.rx.staking-sensitivity.v1` file containing
`schema` and `credits`. Each credit contains UTC `at`, `asset`, a decimal-string
`rate` and an `evidence` description of the eligible reward terms. The model
credits the rate on previously held policy units at the specified time and
assumes the reward is immediately liquid. Document any different eligibility,
lockup or settlement mechanics before using the sensitivity.

## Synthetic checks

```sh
python -m unittest -v \
  apps.agents.tests.test_lab_rx_policies \
  apps.agents.tests.test_lab_rx_protocol \
  apps.agents.tests.test_lab_rx_market \
  apps.agents.tests.test_lab_rx_actual \
  apps.agents.tests.test_rx_import
```

The weekend fixture pools two EUR 5 receipts for 1 BTC at EUR 10. A receipt at the
execution boundary misses that order, remains dust, and later combines with a
settlement for 0.5 BTC after the price rises to EUR 20. Cash ends at EUR 20, and
BTC on receipt marks at EUR 30. The costed 70/30 fixture holds 2 BTC and 1.7 ETH
with EUR 1.215 cash. Its monthly sensitivity pays another EUR 0.115 in fees,
ending at EUR 49.60. Additional cases cover unfunded days, missing direct prices,
prorating, changed recurring settings, missed buys, discretionary mutations,
and staking against already-held units.
