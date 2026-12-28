# Agent Lab screening trial accounting

Before beginning a new search, freeze a trial family rather than just the
winner's report. This optional offline tool inventories the planned trials
and checks that every one has exactly one recorded outcome. It does not read
market data, run models, change existing gate artifact versions, change the
registered #227 pilot, or authorize promotion.

## Freeze

Create a JSON plan with exactly these fields:

- `schema`: `qbt-lab-family-plan-v1`; `family`: a unique experiment ID.
- `code_commit`: full 40-character lowercase Git commit.
- `dataset_sha256`: fingerprint of the ordered dataset manifest. Specify
  instrument, provenance, feature timing, and dataset bounds in that manifest.
- `selection_sha256`: fingerprint of the selection specification. Define
  metrics, criteria, search budget, ranking and tie-break, feature and
  execution assumptions, and how to handle failures before opening results.
- `windows`: half-open `[start, end]` array pairs (end is exclusive) for
  `train`, `validation` and `final` on that dataset's index. Gaps are
  allowed; overlaps and out-of-order windows are rejected. The tool cannot
  prove absence of feature leakage or shared underlying observations.
- `trials`: an array of objects with `trial` (unique trial ID),
  `candidate_sha256` (complete candidate configuration digest), `seed`
  (unsigned 64-bit integer), and `dependence_group` (declared group ID).
  IDs are short ASCII letters, digits, underscores, or hyphens. Register
  each planned search, retry, or repeat separately even if configuration
  and seed are identical. A group is not an estimate of independence.

```sh
python -m apps.agents.lab_family freeze --plan family.json > frozen-family.json
sha256sum frozen-family.json
```

Record the **digest and the exact frozen bytes outside the researcher's
control** before screening. For a #280 review, the existing independent
preregistration workflow can manually record this family digest in its assumptions
file. This CLI does not create, timestamp, sign, or replace those receipts.

## Account for screening

Create a ledger with exactly four fields:

- `schema`: `qbt-lab-family-ledger-v1`.
- `plan_sha256`: canonical plan digest, as above.
- `screening_outcomes`: one entry per registered trial when its screening
  attempt finishes. Each has `trial`, `outcome` (one of `completed`,
  `failed` or `rejected`), and `evidence_sha256` (result, failure record,
  or documented rejection bytes). Retain all referenced evidence, not
  only the successful trials.
- `invalidation`: `null` or a record with `reason` and `evidence_sha256`.
  Reason values are `early_holdout_access`, `material_plan_change`,
  `unregistered_search`, and `lineage_overlap`. Record the invalidated
  attempt and start a new family, rather than rewriting the old freeze.
  Use a genuinely untouched final holdout for a new blind claim.

```sh
python -m apps.agents.lab_family review --plan frozen-family.json \
  --ledger ledger.json --expected-plan-sha256 "$INDEPENDENTLY_RETAINED_DIGEST" > family-review.json
```

Exit 0 means all declared trials are accounted for, **not** screened
successfully or eligible for promotion. Exit 3 means the report records an
incomplete or invalidated family. Exit 2 means validation failed (e.g. unknown
trial, duplicate outcome, changed plan, wrong retained digest).

The plan pin is operator-supplied. Neither this command nor `lab_prereg`
verifies an automated binding from a preregistration artifact to this family.
The report explicitly marks this as unverified. For a subsequent checkpoint,
also pass `--previous-ledger prior.json --expected-previous-ledger-sha256 DIGEST`
using the independently retained prior digest. The review checks the same
plan, preserves all prior outcomes, and cannot clear or change a prior
invalidation. Without both arguments no continuity is checked. A local
comparison proves continuity only against that supplied checkpoint, not that
the checkpoint is authentic, latest, or complete. Preserve an unregistered
attempt's details in the `invalidation.evidence_sha256` evidence; the offending
trial does not belong in the registered outcomes list.

The report separates completion, failure and rejection counts, actual trial
count, unique configurations, declared group count and missing trials.
`screen_results_available` means the ledger records at least one completed
trial in a family not marked invalidated. It is not approval for holdout access
or promotion. The report counts distinct evidence digests and reused
references but does not retrieve the bytes, verify candidate/seed identity or
rule out reuse. Identical bytes can legitimately produce the same digest;
distinct digests alone do not prove separate runs. The hash alone does not establish when someone received a file, who had access,
whether extra unlogged trials were attempted, or whether the reported
datasets have independent lineage. Retain all attempts and successive ledger
checkpoints in a separately controlled registry.

Use the existing comparator and paired block-bootstrap for raw results and
descriptive sensitivity. This first layer does not compute DSR, PBO/CSCV, an
effective independent-trial count, or any selection-adjusted result. The
report makes those gaps explicit; the absence of an estimate is not a pass.
Before promoting any experimental result, independently verify preregistration
and first access, account for all trials (including separate families), and
have a human review the sealed final evaluation and evidence. See
[preregistration and custody](README-lab-prereg.md) and
[the existing shadow gate](README-lab-gate.md#optional-paired-holdout-sensitivity-schema-v3).

For new, preregistered validation families with defensible block-independence
assumptions, the optional [conditional sign/Holm diagnostic](README-lab-multiplicity.md)
adds a multiplicity baseline without changing this ledger or opening the final holdout.
