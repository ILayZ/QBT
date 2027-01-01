# Walk-forward evaluation (#450)

**Evidence status: synthetic only.** No authorized historical test release
or corresponding independently frozen training ledgers were supplied.
No matched prospective LLM bundle was available. The [pilot audit](README-lab-rl-pair.md)
also rules out a claim based on the 168-slot rehearsal. Keep #450 open.

[Example result](examples/agent-lab/rl-score-synthetic.json) contains two
synthetic folds, five seeds per algorithm, 32 steps per trial and zero
complete weeks. Its 30 selected checkpoints were locally scored twice
with byte-identical result SHA-256
`9b9b755ee764768cc3aee59652f8f8153b08f55d1ff0fff1afcac01d1e03d0ad`.
The example contains raw decisions and hashes, not serialized models.
A fresh training run has different ledger and archive hashes.

## Rehearse offline

Set up the [optional CPU environment](finrl_cpu/README.md), keeping
`work` outside the checkout. Run from a clean checkout at repository root.
This generates invented bars and fresh local checkpoints only.

```bash
export FINRL_ARCHIVE="$work/finrl.tar.gz"
python apps/agents/examples/agent-lab/make_rl_history.py "$work/demo"
python - "$work" <<'PY'
import json, sys
from pathlib import Path
from apps.agents.lab_rl_data import build
from apps.agents.lab_rl_protocol import protocol_digest
from apps.agents.lab_prereg import file_digest
work = Path(sys.argv[1])
demo = work / "demo"
path = demo / "plan.json"
plan = json.loads(path.read_bytes())
plan["search"]["steps_per_trial"] = 32
path.write_text(json.dumps(plan))
sha = protocol_digest(plan)
build((demo/"bars.csv").read_bytes(), json.loads((demo/"source.json").read_bytes()),
      work/"build", plan, sha)
(work/"hashes").write_text(sha + " " + file_digest(work/"build/manifest.json") + "\n")
PY
read -r p m < "$work/hashes"
for i in 0 1; do
  "$py" -m apps.agents.finrl_cpu.train --research --archive "$FINRL_ARCHIVE" \
    --protocol "$work/demo/plan.json" --build "$work/build" --fold "$i" \
    --protocol-sha256 "$p" --manifest-sha256 "$m" --seconds 180 --out "$work/fold-$i"
done
python - "$work" <<'PY'
import json, sys
from pathlib import Path
from apps.agents.lab_prereg import file_digest
w = Path(sys.argv[1])
p, m = (w/"hashes").read_text().split()
pins = dict(protocol=p, manifest=m, ledgers=[file_digest(w/f"fold-{i}/ledger.json") for i in range(2)])
(w/"pins.json").write_text(json.dumps(pins))
PY
for name in first replay; do
  "$py" -m apps.agents.finrl_cpu.evaluate --protocol "$work/demo/plan.json" \
    --pins "$work/pins.json" --models "$work" --build "$work/build" --out "$work/$name"
done
cmp "$work/first/result.json" "$work/replay/result.json"
python -m unittest apps.agents.tests.test_lab_rl_score apps.agents.tests.test_lab_rl_pair
```

## Input contract and limits

For independent studies use only authorized, unsealed, previously untouched
test slices from #446 and trusted local #448 checkpoints. Loading SB3 archives
can execute code. Use independently witnessed pins fixed **before** test
release. Never construct them from candidate artifacts as the demo does.
Supply the canonical protocol digest, manifest file SHA-256 and one training
ledger file SHA-256 per fold in order. All algorithms and seeds are required.
A failed trial, changed roster or mismatched selection blocks historical
evaluation. Reject partial output and nonzero exit. File digests cannot
prove that an analyst never saw a test window.

Optionally pass `--matched PATH` for one #449 diagnostic directory plus
its externally pinned `coverage` SHA-256 in pins.json. The protocol must
match. Keep prompt, model and checkpoint windows separate. A failed
matched check excludes that panel independently of historical scoring.

## Interpretation

Each arm uses the same deposits and comparator. Final USD equity includes
cash and BTC at the last close of that fold. Forced rate divides enforced
buys by admitted deposits. Average across seeds within a daily tranche.
Fold metrics describe the mean seed account. The zero-cost sensitivity
replays identical decisions without fees or slippage. Aggregate BTC/USD
uses all daily tranches. The interval calculation excludes partial weeks
per fold and uses the frozen #444 paired procedure with nearest-rank
percentiles. Complete weeks are a proxy for effective sample size, not
proof of independence. Synthetic verdicts are always inconclusive.

Optional `cpu_usd` maps fold index strings to algorithm names to
`{"inference": 0.02, "amortized_training": 0.03}` per mean seed account.
Use the same object shape for `matched_cpu_usd` without fold/algorithm
nesting. Supply estimates in USD for the full window with externally
documented allocation. Omit unknown costs. As in #374, reported amounts
are estimates. This layer has **no verified billing receipts**. It shows
only a hypothetical matched net using reported amounts when all estimates
are supplied. Verified net and billed amounts stay null. Do not claim a
cost advantage without separate receipt validation.
