# Agent Lab: offline comparisons and shadow review

This is an offline research workflow for [the Agent Lab epic](https://github.com/ILayZ/QBT/issues/219).
It compares what a recorded policy would have done with plain scheduled DCA.
It does not call models, obtain data, or place real or simulated broker orders.
The demo uses artificial bars and recorded **fixture** actions, not model outputs
or investment evidence.

## Reproduce the bundled experiment

From the repository root with Python 3.12:

```sh
lab=apps/agents/examples/agent-lab
out="$(mktemp -d)"
python -m apps.agents.lab run --bars "$lab/bars.csv" \
  --spec "$lab/comparison-spec.json" > "$out/comparison.json"
python -m apps.agents.lab replay --bars "$lab/bars.csv" \
  --report "$out/comparison.json" > "$out/comparison-replayed.json"
cmp "$out/comparison.json" "$out/comparison-replayed.json"

python -m apps.agents.lab_gate run --bars "$lab/bars.csv" \
  --spec "$lab/shadow-spec.json" > "$out/gate.json"
python -m apps.agents.lab_gate verify --bars "$lab/bars.csv" \
  --report "$out/gate.json"
python -m apps.agents.lab_report --comparison "$out/comparison.json" \
  --gate "$out/gate.json" --output "$out/report.html"
```

Open `report.html` in a browser. The comparison and per-bar timelines refer
to the full fixture; the training scores for all three policies and each held-out
verdict are shown separately with the pass thresholds and any uncovered bar ranges.
Percentages preserve the recorded precision, including small nonzero values. The report is self-contained and sends no network requests.
Lab CSV and specification files are capped at 2 MiB. Comparisons are limited
to 10,000 bars, 50,000 decisions per policy, and 64 MiB of serialized output;
use a shorter window if the comparison exceeds the limits.

The same contributions enter three isolated ledgers: plain DCA buys at the
next open, a deterministic dip rule can defer, and the recorded challenger
supplies a buy/defer proposal per bar. When no contribution is pending the
proposal is recorded as idle, not as a trade. A deferred contribution must be
spent by its deadline. Contributions whose worst-case fill falls outside a window are
omitted **for all three policies**. The execution fixture applies the same
fees and adverse slippage; it is not a calibrated broker or Rust engine.
Initial cash is an idle reserve; only periodic contributions are invested.
Returns, drawdown and exposure use whole-account equity, so increasing that
reserve can dilute the measured edge and change an absolute gate verdict.
Predeclare the reserve alongside the thresholds and do not resize it after
seeing held-out results.

Freeze the dataset, candidate recipes, windows, thresholds and sizing before
viewing held-out results; do not treat in-sample choices as evidence. Each
half-open window is independently funded without carried positions. Contributions
stay on the full sample's calendar (bar zero plus multiples of the interval)
and must have enough room for the entire deferral cycle. A window with no
eligible contribution is invalid. Training ranks the two challengers by TWR,
then lower drawdown, then the rule on an exact tie. A challenger need not beat
DCA in-sample: holdouts apply the predeclared DCA-relative pass criteria and
can reject the selected challenger, but cannot select another. The
verdict `review` means the predeclared rule passed, not that any policy was
promoted. Gaps are allowed for a predeclared plan, but the verdict and report
explicitly list every uncovered range, including bars before training and after
the last holdout. New artifacts are version 2; version 1 still renders and
verifies under the original rules (no idle proposal events and a restarted
contribution calendar per gate window). Replay verifies the computation, but cannot prove a
researcher had not already seen those held-out bars when setting the plan or
recording the actions. Keep a dated plan and decisions from an as-of feed if
stronger research evidence is required.

To capture timestamped proposals on future bars, see [forward shadow capture](README-lab-forward.md).

The [paper MVP](README-mvp.md) tests broker integration and restart behavior
separately. The seven-day external paper soak remains tracked in #215.

The [offline RL benchmark report and replay runbook](README-lab-rl-report.md) summarize synthetic evidence and open research gaps.
