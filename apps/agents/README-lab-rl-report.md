# Offline RL benchmark report

The research question is whether locked PPO, A2C or DQN policies improve BTC per contributed USD over DCA after execution costs. The preregistered primary threshold is a relative 5 basis points, with paired, fold-stratified weekly block resampling and a three-policy Bonferroni adjustment.

## Evidence and decision

**Bundled synthetic evidence.** The [frozen score and proposals](examples/agent-lab/rl-score-synthetic.json) are from #471. The [reconstructed manifest](examples/agent-lab/rl-report/manifest.json), [protocol](examples/agent-lab/rl-report/protocol.json) and [canonical report](examples/agent-lab/rl-report/report.json) carry the source hashes. The tables below summarize those artifacts. The bundled replay has no historical or matched LLM inputs. See the historical replay command below for a separate historical report. No policy exceeded a supported preregistered threshold. The LLM comparison is inconclusive.

The generated dataset contains 312 invented hourly bars. Two disjoint 36-hour test folds admit two daily contributions each. Each algorithm has five seeds per fold, 32 training steps per trial and checkpoints at steps 16 and 32. The 30 trials are correlated within market periods. There are zero complete seven-day blocks against a minimum of 20, so intervals and effective market sample size are unavailable for inference. The count of complete blocks is a proxy, not a guarantee of independence.

### Aggregate scores

Source [report](examples/agent-lab/rl-report/report.json), [manifest](examples/agent-lab/rl-report/manifest.json), [frozen score](examples/agent-lab/rl-score-synthetic.json). Delta is absolute BTC/USD. Relative intervals are unavailable for all three RL policies.

| Policy | BTC/USD | Delta vs DCA | Verdict |
| --- | ---: | ---: | --- |
| DCA | 0.000099621025 | 0 | Reference |
| Fixed dip | 0.000099678300 | +0.000000057275 | Exploratory |
| Lagged mechanical | 0.000099616050 | −0.000000004975 | Exploratory |
| PPO | 0.000099638965 | +0.000000017940 | Inconclusive |
| A2C | 0.000099640945 | +0.000000019920 | Inconclusive |
| DQN | 0.000099627505 | +0.000000006480 | Inconclusive |

### Fold diagnostics

Source [report](examples/agent-lab/rl-report/report.json) and [manifest](examples/agent-lab/rl-report/manifest.json). Values are mean seed accounts, with two $100 deposits per fold and a $1,000 initial idle reserve. The report includes marked equity, residual cash, TWR, exposure, forced rate, fees and slippage for every arm and zero-execution-cost sensitivity.

| Fold | Policy | Max drawdown | Forced rate | Mark USD |
| --- | --- | ---: | ---: | ---: |
| 0 | DCA | 0.03535% | 0% | 10,028 |
| 0 | PPO | 0.03662% | 50% | 10,028 |
| 0 | A2C | 0.03662% | 30% | 10,028 |
| 0 | DQN | 0.03644% | 30% | 10,028 |
| 1 | DCA | 0.06903% | 0% | 10,002 |
| 1 | PPO | 0.06290% | 50% | 10,002 |
| 1 | A2C | 0.06257% | 30% | 10,002 |
| 1 | DQN | 0.06642% | 20% | 10,002 |

The first fold's RL arms underperform DCA, and the second fold's small positive differences cannot establish an edge. The native dip rule is forced on every contribution in this fixture. The short synthetic path, common seeds and forced deadlines limit interpretation. Each proposal is applied after one hour and filled at the following open. The first action is defer. Each fold resets its account and uses identical funding and execution assumptions.

Execution fees and slippage are recorded in the report. Training amortization, CPU inference, LLM receipts and verified billing are unknown. No net operating advantage can be established. Matched LLM evidence requires a separate pinned forward window and complete receipt semantics. No promotion, routing or broker settings change.

## Offline replay runbook

From the repository root with Python 3.12 and no ML packages or network access

```bash
work=$(mktemp -d)
python -m apps.agents.lab_rl_report --out "$work/replay"
for file in protocol.json manifest.json report.json; do
  cmp "$work/replay/$file" "apps/agents/examples/agent-lab/rl-report/$file"
done
python -m unittest apps.agents.tests.test_lab_rl_report -v
```

The report SHA-256 is `3933a7c2369a4c3f9918b65655db5b122d560dd82f1b8cf3d8fcc4e6ea9a7711`. Replay reconstructs the synthetic dataset and manifest, checks the pinned score digest and fold identities, recomputes policy selection and all account metrics, and compares aggregate results. Changed fixture bytes, including policy hashes, fail the pin. No model weights are distributed, so replay cannot independently authenticate the recorded weight hashes. The tests also reject changed bars and swapped folds.

## Replay a historical-only evaluation

Use the approved local output of the #450 evaluator and keep its inputs outside Git.
Record the printed SHA-256 from the successful evaluator run separately from its
`result.json`. Use the original frozen protocol and the build and model directories
from that run. Replay uses only their manifest, test bars and features, and training
ledgers. With the v2 evaluator, keep the build's `valuation-only.json` sidecar in
place. Replay verifies its hash and applies the same execution safeguards in
both the primary and zero-execution-cost panels. Use the v2 evaluator code to
replay a v2 study. The model weights are needed only for the earlier evaluator run.

```bash
python -m apps.agents.lab_rl_report --out "$work/historical-report" \
  --historical-score "$evaluation/result.json" --score-sha256 "$score_sha256" \
  --protocol "$protocol" --build "$build" --models "$models"
```

The command creates `report.json`, `manifest.json` and `protocol.json` in the
new output directory. The report's `sources` identifies the evaluator result,
bundle manifest, frozen protocol and per-fold training ledgers by SHA-256. Each
fold's `inputs` identifies its exact test window and source artifacts. Consult
`coverage` for source provenance, `clock` for execution timing, `search` for
training budgets, and each fold's `arms` for account metrics and operating costs.
`aggregate.complete_blocks` is the count of disjoint complete seven-day blocks
available for paired inference. The aggregate also records relative confidence
intervals when estimable, incomplete tails and the DCA-relative verdict. Inspect
`decision.exceeded` for algorithms whose interval cleared the preregistered
threshold. Historical samples below the block minimum and the unavailable
matched panel are inconclusive.

Historical replay uses the independent score digest to pin frozen proposals and
checks the linked files, recorded checkpoint and policy hashes, fold mapping,
validation-based selections, and recomputed account and aggregate metrics. It
does not rerun inference. A failed evaluator run stays a blocked evaluation and
its failure details remain in the local evaluator output. This entry point
accepts completed historical-only output with unknown operating costs, including
the public historical study without a matched LLM window.

## Further research

See the [training and scoring runbook](README-lab-rl-score.md) for trusted local checkpoint evaluation and external pins. The opt-in [CPU workflow](../../.github/workflows/finrl-cpu.yml) runs bounded real backend training on synthetic data. Default CI runs only the frozen proposal replay. Keep raw journals, licensed bars, credentials and checkpoints outside Git. Obtain independently witnessed protocol, manifest and ledger pins before authorized unsealed historical scoring. A matched forward panel needs its own pinned coverage and complete observations. Report missing panels as inconclusive and retain all attempted trials and failures. Missing cost receipts remain unknown. Synthetic replay cannot establish the historical or matched comparison.
