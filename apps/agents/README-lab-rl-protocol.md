# RL benchmark protocol v1

Freeze before training or scoring. The example uses twelve invented hourly
bars at USD 10,000. It exercises the contract only and is far too short for
features, inference or a performance claim.

```sh
lab=apps/agents/examples/agent-lab
python -m apps.agents.lab_rl_protocol "$lab/rl-protocol.json" --bars "$lab/rl-bars.csv" --freeze
python -m apps.agents.lab_rl_protocol "$lab/rl-protocol.json" --bars "$lab/rl-bars.csv" \
  --verify 497f403a44a386802d58de44fd5935f8a6d3b78a2f7ed79e36aac615c43b351b
python -m unittest apps.agents.tests.test_lab_rl_protocol -v
```

Record the SHA-256 of canonical JSON (sorted compact ASCII with a final LF)
in an [independently witnessed registration](README-lab-prereg.md) alongside
code, feature definitions, approved input manifests, checkpoint schedule,
hyperparameters and model/prompt identity. Verify against that external value
before scoring. Re-freezing after seeing results is a new experiment.
The validator checks schema, plan and exact bars bytes. Dataset quality,
coverage of the half-open UTC intervals and causal warm-up are checked by
the importer (#446). Do not use the digest as evidence of independent custody.

## Hand calculation

Reset funding and the proposal queue at every slice boundary. In each
four-bar example slice deposit USD 100 at open 0. Keep USD 1,000 idle.
Use native [comparator](README-lab-comparator.md) costs and the
[forward clock](README-lab-forward.md) for all proposal streams.

| Arm | Close 0 | Close 1 | Close 2 | Fill |
| --- | --- | --- | --- | --- |
| Native DCA | Buy | Idle | Idle | Open 1 |
| Native dip on flat bars | Defer | Defer | Forced buy | Open 3 |
| Lagged always-buy | Default defer | Apply buy from 0 | Idle | Open 2 |
| RL/LLM always-defer | Default defer | Apply defer from 0 | Forced buy | Open 3 |

Observation i produces a proposal applied at close i+1, eligible at open
i+2. Record unused tail proposals. Never carry them across slices. At a
flat open the adjusted price is 10000 × 1.0005 = 10005. Floor
100 / (10005 × 1.001) to eight decimals for 0.00998501 BTC, leaving
1000.00007492495 USD including idle cash. With 27 bars the next deposit at
24 has no open 27 for a forced fill, so all arms exclude it. With 28 bars
all admit it.

## Decision rule

- Historical panel: one trial per seed per algorithm per fold. Select the
  checkpoint maximizing mean validation BTC per contributed USD over all
  seeds, breaking ties by earliest step. Freeze before testing. Register
  all attempts including failures under #373. No retries on test data.
- Primary family: three paired differences versus native DCA, one each for
  PPO, A2C and DQN. Divide acquired BTC after fees and slippage by equal
  contributed USD, excluding idle capital. Average seeds within each
  tranche. Report differences in BTC/USD and relative to DCA in basis points.
- Within each disjoint test fold group consecutive daily tranches into
  complete nonoverlapping seven-day blocks from the start. Report trailing
  partial blocks separately. Resample complete paired blocks with replacement
  within each fold, retaining fold counts. Use the same draws across arms.
  Recompute the relative difference of pooled means for each of 20,000
  draws (seed 444). Use two-sided percentile intervals with tail probability
  0.05/(2 × 3). A lower bound above +5 bps supports a useful gain. An upper
  bound at or below +5 rules it out under these assumptions. Crossing the
  threshold is inconclusive. Blocks approximate dependence and do not
  guarantee independent regimes.
- Exploratory only: native dip, lagged always-buy and a separate matched
  LLM panel on identical observations, funding and timestamps. Require
  recorded proposals and pinned identities. Never pool unmatched history
  with that panel. Report residual cash, terminal marked value, TWR,
  drawdown, exposure, forced buys and inference USD separately. Unknown
  costs preclude a net-value claim.
- Fewer than 20 complete blocks, degenerate resamples, undefined ratios,
  overlapping test data or missing required slots make the affected panel
  inconclusive. Never impute missed proposals. Record a failed trial and
  invalidate its family. No result authorizes deployment.
