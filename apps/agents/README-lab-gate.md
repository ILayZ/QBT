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
half-open window independently resets the schedule, portfolio, and rule
history, using its own slice of recorded actions. The gate hashes each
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
