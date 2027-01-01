# QbtDcaEnv for the hourly BTC/USD benchmark

Install the [optional CPU environment](README.md) and run from the repository root.
The normal Agent Lab tests do not import the optional environment.

```sh
python -m unittest apps.agents.tests.test_lab apps.agents.tests.test_lab_rl_protocol -v
"$py" -m unittest apps.agents.finrl_cpu.check_env -v
```

Use a verified [v1 protocol](../README-lab-rl-protocol.md) and hash-checked
slice files from #446. Verify those inputs **before** constructing any
environment. The environment checks row alignment and shape. It cannot
establish provenance or prove that supplied features were causally computed.

```python
from pathlib import Path
from apps.agents.finrl_cpu.dca_env import QbtDcaEnv

train = Path("build/fold-0/train")
episodes = QbtDcaEnv.training_episodes(train / "bars.csv", train / "features.csv", plan["lab"])
for env in episodes:
    observation, info = env.reset(seed=447)
    while True:
        observation, reward, terminated, truncated, info = env.step(1)  # lagged always-buy
        if terminated or truncated:
            break
```

For validation or testing use `QbtDcaEnv.from_csv(bars_path, features_path, plan["lab"])`
on one slice of at most 10,000 rows. Only the training iterator splits
longer histories. Each 9,984-hour chunk ends at a daily boundary, leaving
at least 17 rows in the last episode when splitting. All eligible tranches
and rows are retained. The cash account and first-slot defer reset for each
episode. Register these additional resets, since a proposal from the
previous day cannot cross that boundary. Features retain their original
causal context. Never concatenate episode account returns for evaluation.

## Clock and observations

- The observation at close i is a float32 vector of four precomputed values
  (1h return, 24h return, 24h volatility, candle return), cadence phase
  `(i % every_bars) / every_bars`, remaining pending count after this close,
  and bars to the earliest pending decision deadline (zero if empty).
- Action 0 requests defer and 1 requests buy. Reset settles bar zero with
  the default defer. Each step from close i advances through open and
  close i+1. Apply that proposal at close i+1, eligible at open i+2.
  Per-tranche deadline overrides and idle slots follow the shared
  [comparator](../README-lab-comparator.md).
- Record each step's `info["proposal"]` for raw replay. Shift **once** for
  the comparator with `["defer", *raw[:-1]]`. Reset and nonterminal
  `info["events"]` contain native agent and DCA events, including enforced
  decisions. The last raw proposal is retained but never applied. Its step
  returns zero reward, a zero terminal vector, and final metrics. There are
  exactly as many steps as rows. No truncation or terminal liquidation.

## Objective fixed for #447

Register this module version and constants with the training plan before
scoring. Set **gamma = 1** for every backend. The reward on entering a
bar is 100,000,000 times the difference between agent and native DCA
BTC filled at that open, including fees, slippage and lot rounding.
Dust earns zero. No future price or unrealized equity enters the reward.
The sum divided by the fixed scale is terminal incremental BTC, equivalent
to maximizing BTC per contributed USD for equal funding in one window.
Use the exact comparator ledger for reporting. The synthetic checks use
`math.fsum` with absolute tolerance 1e-12 BTC for float rewards. Keep
the ledger for larger values where floating point can lose precision.
