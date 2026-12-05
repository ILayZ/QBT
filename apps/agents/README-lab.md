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
to the full fixture; the train score and each held-out verdict are shown
separately. The report is self-contained and sends no network requests.
Lab CSV and specification files are capped at 2 MiB. Comparisons are limited
to 10,000 bars, 50,000 decisions per policy, and 64 MiB of serialized output;
use a shorter window if the comparison exceeds the limits.

The same contributions enter three isolated ledgers: plain DCA buys at the
next open, a deterministic dip rule can defer, and the recorded challenger
supplies a buy/defer decision per bar. A deferred contribution must be spent by
its deadline. Contributions whose worst-case fill falls outside a window are
omitted **for all three policies**. The execution fixture applies the same
fees and adverse slippage; it is not a calibrated broker or Rust engine.
Exposure and flow-adjusted drawdown are important alongside equity and fees.

Freeze the dataset, candidate recipes, windows, thresholds and sizing before
viewing held-out results; do not treat in-sample choices as evidence. Each
half-open window is independently funded and starts a fresh schedule. Training
selects one challenger; holdouts can reject it but cannot pick another. The
verdict `review` means the predeclared rule passed, not that any policy was
promoted. The program can replay the reported computation, but cannot prove a
researcher had not already seen those held-out bars when setting the plan or
recording the actions. Keep a dated plan and decisions from an as-of feed if
stronger research evidence is required.

The [paper MVP](README-mvp.md) tests broker integration and restart behavior
separately. The seven-day external paper soak remains tracked in #215.
