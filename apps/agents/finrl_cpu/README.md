# Optional FinRL CPU compatibility check (#445)

Use a fresh CPython 3.12 virtual environment on Linux x86-64 (glibc 2.28+,
including Ubuntu 24.04 under WSL2). No changes to the standard Agent Lab
installation. Provision dependencies and the source archive online once.

```bash
cd apps/agents/finrl_cpu
work=$(mktemp -d)
python3.12 -m venv "$work/venv"
py="$work/venv/bin/python"
"$py" -m pip install --require-hashes --no-deps -r requirements.lock
"$py" -m pip check
rev=be9fca7f592fabada1efce64ffeb013b07a5c453
curl -fsSL -o "$work/finrl.tar.gz" "https://codeload.github.com/AI4Finance-Foundation/FinRL/tar.gz/$rev"
```

Disconnect if desired, then run in the same shell.

```bash
"$py" -I smoke.py "$work/finrl.tar.gz" > "$work/smoke.log" && tail -1 "$work/smoke.log"
```

The last line is JSON. Read it only on exit zero. The manual **FinRL CPU
smoke** workflow uses a fresh network namespace for this step. Local runs
guard Python socket calls, which alone cannot prevent native network I/O.
No provider credentials or market data are needed.

## Exactly what runs

- [FinRL source](https://github.com/AI4Finance-Foundation/FinRL/tree/be9fca7f592fabada1efce64ffeb013b07a5c453)
  (MIT, AI4Finance Foundation Inc.) provides DRLAgent.get_model and
  train_model for PPO and A2C. DQN runs directly through SB3. No fallback.
- Full FinRL import reproducer in this minimal environment, from the unpacked
  upstream root: `"$py" -c 'from finrl.agents.stablebaselines3.models import DRLAgent'`.
  The package initializer eagerly imports paper trading and fails with missing
  `alpaca_trade_api`. The smoke stages five unmodified modules and LICENSE
  after individual SHA-256 checks in a disposable package with an empty
  initializer. It exercises only the training subset. No broker dependencies
  or full FinRL installation are supported here.
- Gymnasium CartPole-v1 supplies synthetic discrete actions. SB3 wraps one
  environment. FinRL's default reward callback runs with TensorBoard output
  disabled. Use native model.predict because FinRL's DRL_prediction assumes
  a stock dataframe and get_sb_env. The test checks optimizer updates,
  saves and reloads temporary checkpoints, and verifies legal, identical
  deterministic predictions. Any exception fails the job. No skip path.
- Keep requirements.lock separate. It pins the Python 3.12 Linux CPU wheel
  directly and all transitive packages. Review source hashes and license on
  upstream updates. Regenerate hashes with `uv pip compile --generate-hashes
  --no-header --no-annotate` on a reviewed list of exact versions.

## Resource envelope

One Linux CPU sandbox run with a single PyTorch thread took 18.25 seconds
including imports, peak process RSS 456.4 MiB, excluding provisioning.
The installed environment occupied about 1.1 GiB. This should fit a 16 GB
laptop. Measure local wall_seconds and peak_rss_mib from the JSON.
This is a 32-step compatibility test per backend, not evidence about
trading performance or the cost of training on full history.
