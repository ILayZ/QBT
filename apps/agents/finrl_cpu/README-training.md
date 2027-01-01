# CPU training for a single frozen Agent Lab fold

Use the [isolated CPU setup](README.md) and a clean Git checkout. Run from
the repository root with outputs outside the checkout. The following test
generates the synthetic history, removes the selected test directory, and
exercises all three backends, two checkpoints and deterministic reloads.

```bash
export FINRL_ARCHIVE="$work/finrl.tar.gz"
"$py" -m unittest apps.agents.finrl_cpu.check_training -v
```

For retained smoke artifacts, first run the [synthetic build](../README-lab-rl-data.md)
using the same work directory. The one-seed 32-step mode accepts that demo only.

```bash
"$py" -m apps.agents.finrl_cpu.train --smoke --archive "$FINRL_ARCHIVE" \
  --protocol "$work/demo/plan.json" --build "$work/build" --fold 0 \
  --protocol-sha256 ae751263977138da3cd952ea874ec4bbd56bb72249401f9e177031690ba3b036 \
  --manifest-sha256 "$(sha256sum "$work/build/manifest.json" | cut -d' ' -f1)" \
  --seconds 180 --out "$work/smoke"
```

## Research

Register the code SHA, protocol digest, independent split manifest digest,
halfway and final checkpoints, model parameters in training_backend.py, and
[episode reset and reward conventions](README-dca-env.md) before training.
Provide only manifest.json and fold-N/{train,validation} files. Keep test
files and the source dataset elsewhere. Supply the two trusted digests from
registration. A hash computed from the current input alone cannot prove custody.

```bash
timeout -k 15s 7210s "$py" -m apps.agents.finrl_cpu.train --research \
  --archive "$FINRL_ARCHIVE" --protocol "$PLAN" --build "$SPLITS" --fold 0 \
  --protocol-sha256 "$PROTOCOL_SHA" --manifest-sha256 "$MANIFEST_SHA" \
  --seconds 7200 --out "$work/research-fold-0"
```

One process runs one fold, 5–16 seeds per algorithm, 32–1,000,000 steps
per trial divisible by 16, up to 200,000 hourly training rows. No automatic
retries. The external timeout covers a noninterruptible native extension.
Keep the manual workflow or an equivalent isolated network namespace for
network isolation. The Python socket guard cannot monitor native libraries.

FinRL DRLAgent trains PPO and A2C, SB3 trains DQN directly. Each run cycles
through independent training episodes and uses gamma 1. Validation reads
fixed features, checks weights and registered buffers before and after
inference and restores the training random streams. Only newly written
local checkpoints are reloaded. Never load an untrusted policy archive.

The atomic ledger.json records configuration, revisions, fold, dependencies,
digests, per-seed curves and process high-water RSS. Each algorithm/seed/step
directory contains policy.zip and proposals.json with raw validation proposals
and the application index, including a final null. Freeze the ledger digest
externally before any separate scoring. Select one step for all seeds per
algorithm by maximum mean validation BTC per contributed USD, earliest tie.
A failed or missing trial invalidates its family. Reject any incomplete ledger
or nonzero exit. These validation exports cannot support out-of-sample claims.

A Linux CPU sandbox smoke took 16.77 s with 463.7 MiB peak process RSS
including imports. Provisioning is excluded. One thread, deterministic PyTorch
operations and fixed seeds reduce variability. CPU architecture, library
versions, ZIP metadata and runtime counters can differ across runs.
Compare policy digests and raw decisions separately from archive bytes.
