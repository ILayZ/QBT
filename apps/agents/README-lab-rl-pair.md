# Matched forward replay

Run the deterministic synthetic example offline from the repository root.

```sh
work=$(mktemp -d)
f="$work/fixture"
python -c 'from pathlib import Path; import sys; from apps.agents.tests.test_lab_rl_pair import fixture; fixture(Path(sys.argv[1]))' "$f"
python -m apps.agents.lab_rl_pair --forward "$f" --rl "$f/rl.json" \
  --protocol "$f/protocol.json" --pins "$f/pins.json" --out "$work/pair"
for policy in llm rl; do
  file="$work/pair/$policy.json"
  python -m apps.agents.lab replay --bars "$work/pair/bars.csv" --report "$file" | cmp - "$file"
done
python -m unittest apps.agents.tests.test_lab_rl_pair -v
```

Only use an already authorized, unsealed, unpacked [forward export](README-lab-forward.md).
The verifier checks **all** rows and receipts, including other windows, before selecting
one registered holdout. Never point it at sealed evidence. The CLI writes a new directory.
On failure it exits 2 and reports the exclusion in coverage.json without scoring an arm.

## Input and clocks

Provide independently held pins as a JSON object with the following fields.

| Field | Origin |
| --- | --- |
| registration_sha256 | Witnessed forward registration covering model, prompt, engine, feed and costs |
| journal_head_sha256 | Independently checkpointed final forward record |
| protocol_sha256 | [Frozen RL protocol](README-lab-rl-protocol.md) canonical digest |
| rl_sha256 | Exact raw qbt-rl-proposals-v1 export bytes from the trusted inference runner |
| holdout | Zero-based preregistered window index |

Do not reconstruct missing pins from untrusted files. Validate feature and
checkpoint lineage externally. Each RL export covers precisely the selected
slice, including idle rows. The feed ID must match literally. For validation
and test the dates must match the specified protocol fold. A forward window
must begin at or after its test end. Use the same absolute daily funding phase
as forward replay. The current RL environment starts its calendar at zero,
so this adapter rejects windows whose first absolute slot is not divisible
by 24, including [40,104). Both supported forward templates require this
check because current gate reports use aligned scheduling.

Coverage records the absolute slot, UTC bar open, observation hash, two raw
proposals and local application index. Each initial action defaults to defer.
A proposal from close i is applied at close i+1, eligible at open i+2.
The last proposal has null application index. The verifier regenerates both
forward action files and checks each raw RL application index. A mislabeled
pre-shifted stream with forged raw provenance cannot be detected from action
values alone. Keep each prompt, model, checkpoint and split separate.

| Synthetic coverage | Result |
| --- | --- |
| Registered slots / paired slots | 72 / 24 |
| Eligible daily deposits / complete weeks | 1 / 0 |
| First fill in the selected window | LLM open 2, RL open 3 |
| Verdict | Insufficient blocks, diagnostic only |

## Pilot eligibility

[Issue #227](https://github.com/ILayZ/QBT/issues/227) describes an operations
trial using hourly Kraken BTC/USD. Even 168 timely slots allow at most seven
daily tranches across the entire week, fewer in held-out windows. Independence
is unproven. No authorized exported bundle with externally witnessed model,
prompt, data hashes and contemporaneous RL checkpoint was verified here.
The pilot predates this RL registration. Prior exposure, training cutoff and
matching information sets cannot be certified. The LLM may have additional
prompt context while RL uses trailing features and schedule state. A later
replay could only be retrospective. No winner or cost advantage follows.

For a new prospective study, first freeze policies, cutoff, prompt, context,
feed, costs and independent custody. One design allowing 20 complete seven-day
blocks in **each** of two separate holdouts uses 24 setup hours plus two
3,360-hour windows. That requires 6,744 hourly calls per pinned prompt and
model (281 days), assuming one call per slot and no retries. This is a design
estimate, not authorization. Do not backfill gaps. Any missed required slot
invalidates the panel. Keep inference costs separate from execution costs.
