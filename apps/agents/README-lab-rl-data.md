# Offline hourly BTC/USD datasets

Use Python 3.12 from the repository root. This synthetic rehearsal needs no
network, exchange, model or access to sealed data.

```sh
work=$(mktemp -d)
python apps/agents/examples/agent-lab/make_rl_history.py "$work/demo"
python -m apps.agents.lab_rl_data --bars "$work/demo/bars.csv" \
  --source "$work/demo/source.json" --out "$work/import"
python -m apps.agents.lab_rl_data --bars "$work/demo/bars.csv" \
  --source "$work/demo/source.json" --out "$work/build" \
  --protocol "$work/demo/plan.json" \
  --verify ae751263977138da3cd952ea874ec4bbd56bb72249401f9e177031690ba3b036
python -m unittest apps.agents.tests.test_lab_rl_data -v
```

The example has 312 invented bars, two expanding folds and no evidentiary
value. Each output directory must be new. Only consume completed builds
with a manifest. Keep real inputs and outputs outside the repository.

## Import and freeze

1. Obtain authorized spot BTC/USD data locally. Use UTF-8 CSV with exactly
   `timestamp,open,close`. Every timestamp denotes the UTC **open**
   (e.g. `2024-01-01T04:00:00Z`). Rows must be contiguous, complete hours
   with positive fixed-point prices of at most eight decimal places.
2. Supply JSON like the generated `source.json` with symbol `BTC/USD`,
   convention `utc-hour-open`, venue, rights statement and UTC `as_of`
   no later than now. The last bar must close by this cutoff. Source rights
   and instrument identity are author attestations. Verify them independently
   against the venue. Never relabel BTC/USDT or reuse pilot data.
3. Run import without protocol flags. It writes canonical `bars.csv` (LF,
   normalized decimal strings) and `provenance.json` with source and
   canonical hashes, UTC coverage and row count. Register the provenance,
   feature code and canonical hash with the [protocol](README-lab-rl-protocol.md).
4. Build using the same raw inputs, frozen plan and independently held
   protocol digest. Check provenance against the registered copy. Inspect
   `manifest.json` for hashes of each split, training moments, exclusions
   and funding resets. Keep test files under independent custody until
   selection is frozen. Only pass the intended split to each consumer.

## Timing, purging and scaling

Fold intervals are half-open in UTC. All folds have a common training start,
strictly increasing training ends and ordered disjoint tests. A later fit
may include older completed periods. Each training interval must exceed
168 hours, which excludes the pilot and does not establish sample adequacy.
Validation and test each fit the 10,000-bar comparator limit. Training may
span years. See `fold-0/train/`, `fold-0/validation/`, `fold-0/test/`, etc.

Each directory contains aligned `bars.csv` and `features.csv` for #447.
Use `QbtDcaEnv.training_episodes` for long training histories (9,984-hour
chunks while more than 10,000 rows remain, then one final episode). Reset
at each boundary without dropping rows. Use one uninterrupted episode per scored
split. Never split a test to fit the comparator.

- At close t use simple close returns over 1 and 24 hours, population standard
  deviation of the last 24 hourly returns, and close/open minus one.
  Each split may use the preceding 24 closed bars for context only. They
  do not generate rewards or deposits. The environment adds schedule state.
- Standardize each training row with expanding population moments through
  that close. Use scale 1 for zero variance. Freeze final training moments
  for validation and test. No future label or execution price enters features.
- Each slice starts with fresh funds, local bar 0 and an empty proposal
  queue. Default to defer at the first close. Retain the last two rows
  for accounting only with respect to new proposals, since they cannot
  fill inside the slice. Never forward a proposal across a boundary.
  The comparator excludes deposits in the last three rows for every arm.
  A 27-row slice therefore admits only the deposit at 0, excluding the
  deposit at 24. Preserve the final prices to settle earlier obligations.
