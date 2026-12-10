# Agent Lab shadow evaluation gate

The gate is offline and cannot promote a policy or place an order. It compares
the same two challengers as the comparator (deterministic deferral and a
recorded agent) against DCA. Record the candidates and criteria before reviewing
any performance results. The gate enforces window isolation and reproduces
the provided plan; it does not authenticate when that plan was written or
whether a recorded agent made its choices without future input.

Use the comparator's complete input spec as `lab_spec`, with one action per
bar in the original dataset, and add:

```json
{
  "version": 1,
  "lab_spec": {},
  "train": [0, 100],
  "holdouts": [[100, 200], [200, 300]],
  "thresholds": {
    "min_bars": 100,
    "min_return_advantage": "0.01",
    "min_drawdown_reduction": "0.02",
    "max_return_shortfall": "0.005"
  }
}
```

Replace the placeholder `lab_spec` with that full comparator spec. Each
half-open window independently resets the portfolio and rule history, using
its own slice of recorded actions. The contribution schedule stays aligned
to the original bar calendar; only contributions with a full decision and
fill cycle inside the window are included (schema v2 and later). The gate hashes each
window's bars and absolute boundaries separately from the whole input file.

Training selects one challenger by the highest time-weighted return (TWR),
then lowest maximum drawdown, then the rule on an exact tie. Had the other
challenger won in a holdout, it cannot take the selected one's place. Every
holdout must meet at least one frozen criterion: the minimum TWR advantage,
or both the minimum drawdown reduction and maximum permitted TWR shortfall.
All thresholds are absolute percentage-point differences expressed as
fractions: `"0.01"` means one point. A pass returns `review`, not automatic
promotion. These isolated replay results are not predictions of live returns.

```sh
python -m apps.agents.lab_gate run --bars bars.csv --spec plan.json > gate.json
python -m apps.agents.lab_gate verify --bars bars.csv --report gate.json > checked.json
cmp gate.json checked.json
```

Verification produces the same canonical bytes only for an unchanged dataset
and consistent saved report. A newly generated plan/report pair is not proof
of a prior preregistration. Save the original plan and input hashes before
examining holdout outcomes for independently auditable research.

## Optional paired holdout sensitivity (schema v3)

For descriptive diagnostics, choose and record an unsigned 64-bit seed
before looking at the holdouts:

```sh
python -m apps.agents.lab_gate run --bars bars.csv --spec plan.json --bootstrap-seed 42 > gate.json
python -m apps.agents.lab_gate verify --bars bars.csv --report gate.json > checked.json
cmp gate.json checked.json
python -m apps.agents.lab_report --comparison comparison.json --gate gate.json --output report.html
```

The seeded sampler uses moving blocks of `floor(sqrt(window_bars))` bars.
For each of 512 full-length resamples it draws from the contiguous in-window
blocks, using the **same starts** for DCA and the selected challenger, and
truncates the final sampled block if needed. It compounds each policy's
realized per-bar TWR factors (derived from the comparator's published TWR
index, initially 1), then recomputes each path's maximum drawdown including
across block boundaries. The artifact and report show the 5th and 95th
nearest-rank percentiles of the paired TWR advantage and drawdown reduction.
A window with fewer than 64 regular bars, uneven spacing, or an unusable TWR
path displays an explicit unavailable reason, not a zero or guessed range.
A valid TWR index that rounded to zero is unusable for computing ratios;
missing, out-of-order or malformed observations in an eligible window are
errors instead. The last partial block is a prefix of a draw from the same
full-block start population.

These are **descriptive sensitivity ranges, not confidence intervals**.
The calculation resamples returns observed after each policy ran; it does
not rerun trading decisions or cash flows on synthetic market histories.
The block rule and minimum window are practical defaults, not proofs of
independence or stationarity. Identical realized paths have a degenerate
zero range; that is not evidence that the underlying policies are identical.
This diagnostic does not adjust for choosing one of two challengers on
training, the OR between return and drawdown criteria, or trying alternate
plans. It cannot change a verdict or qualify a policy for promotion. A
calibrated statistical gate would need separate preregistration of its
hypotheses, data requirements and multiplicity policy.

For a gate spec v1, omitting the flag writes a schema v2 artifact; using
it writes a schema v3 artifact. Artifact schemas v1 and v2 verify under
their original rules. A schema v3 artifact replays with its saved seed. A seed in the artifact is not evidence of prior preregistration.

## Optional preregistered sensitivity guard (spec v2, artifact v4)

For a stricter **screen for human review**, take the full spec above, set its
top-level `"version"` to `2`, and add this top-level field:

```json
"evidence": {"seed": 42, "min_holdouts": 2, "min_total_holdout_bars": 128}
```

Freeze these settings with the windows and thresholds before seeing results.
Every holdout must also contain at least 64 bars. For example, two 64-bar
holdouts meet the example's coverage if the ordinary `min_bars` permits them.
The gap ranges are not counted. Run and verify as above, without
`--bootstrap-seed`: v2 pins the seed in the plan itself. Forward capture
registration also accepts this gate template and includes it in the plan hash
and exported shadow spec.

Each holdout's point estimates and the lower ends of its paired resampling
ranges must pass **the same** frozen criterion: either both return advantages
clear the minimum, or both drawdown reductions clear their minimum and both
return advantages stay within the permitted shortfall. If a point-estimate
pass lacks usable sensitivity ranges, the verdict is rejected. An applicant
with an identical realized path to DCA still cannot pass.

This is a robustness rule over descriptive resamples, **not** a confidence
test, a multiple-comparison correction, or evidence of live performance.
There is no automatic promotion. An unmodified v1 spec keeps its existing
default v2 output and optional report-only v3 behavior. Existing artifacts v1,
v2 and v3 still verify under their original rules.

For team decisions with an independent witness and a final untouched holdout,
use the optional [offline preregistration workflow](README-lab-prereg.md).
