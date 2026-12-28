# Conditional screening selection adjustment (RES-05)

A single favorable backtest is not sufficient evidence after trying many
configurations. Use the existing [family registry](README-lab-family.md) to
account for **all** planned trials, failures and repeat searches. The optional
sign/Holm diagnostic is a deliberately small family-wide baseline under
[RES-05](https://github.com/ILayZ/QBT/issues/373). It runs offline, never reads
market data or a sealed final holdout, never modifies earlier registrations,
and is not a promotion gate.

## Freeze before screening

Use only a **new** family. Its existing plan's `selection_sha256` must be the
digest of the canonical diagnostic design below. Separately retain the exact
selection-rule bytes and assumption review, as well as the plan, outside the
researcher's control. This script checks digest consistency, not independent
custody, first access, or truth of the assumptions. Do not change previously
registered experiment contracts.

```json
{
  "schema": "qbt-lab-sign-holm-design-v1",
  "method": "one_sided_sign_holm",
  "metric": "paired_twr_advantage_vs_dca",
  "phase": "validation",
  "alpha": "0.05",
  "blocks": [[100, 120], [140, 160], [180, 200], [220, 240],
             [260, 280], [300, 320], [340, 360], [380, 400]],
  "block_dependence": "independent_assumed",
  "assumption_review_sha256": "<64 lowercase hex characters>",
  "selection_rule_sha256": "<64 lowercase hex characters>"
}
```

- Block intervals are half-open source-bar ranges, ordered, disjoint, and
  contained in the plan's validation window. The diagnostic uses the exact
  common blocks for every completed trial; they cannot be selected afterward.
- The metric is a paired difference in time-weighted return relative to DCA
  on the same block and execution assumptions. Compute these externally with
  the existing comparator and freeze the extraction/selection rule. A positive
  difference means the candidate did better on that block. The validator
  does not verify how the differences were extracted or whether other metrics
  were screened; preserve underlying evidence.
- `block_dependence` may instead be `known_dependent` or `unresolved` with
  `assumption_review_sha256: null`. The report then withholds inference.
  Non-overlap **does not imply independence**. The first option is a
  reviewable assumption, never a proof. Common market shocks, serial
  correlation, selection of favorable intervals, and adaptive strategies
  can all violate this premise; absent a defensible review, use unresolved.
- At least eight non-tied block signs per trial are required. This threshold
  is a conservative reporting floor and does not guarantee power or validity.

After screening, each completed trial's ledger evidence digest must identify
the canonical per-trial metric record, referenced in an evidence document.

```json
{
  "schema": "qbt-lab-sign-holm-evidence-v1",
  "plan_sha256": "<the frozen plan digest>",
  "trials": [{
    "trial": "candidate-01",
    "plan_sha256": "<the frozen plan digest>",
    "differences": ["0.01", "-0.02", "0.003", "0", "0.04", "0.001", "-0.007", "0.02"]
  }]
}
```

The example shows one trial; include each completed trial exactly once and
no failed or rejected trial. Compute canonical digests using
`apps.agents.lab_family.canonical` and `digest` as in the registry. Do not
substitute hash labels for independent provenance; retain the metric extraction
and original per-block comparator artifacts as well. If the family is missing
any trial outcomes or has a declared invalidation, no tests are computed.

```sh
python -m apps.agents.lab_multiplicity \
  --plan frozen-family.json --ledger ledger.json \
  --design design.json --evidence sign-evidence.json \
  --expected-plan-sha256 "$INDEPENDENTLY_RETAINED_DIGEST" > sign-holm-report.json
```

Exit 0 reports at least one **conditional diagnostic**; exit 3 reports
unavailability (incomplete/invalidated, dependence unsupported, or no
testable trials); exit 2 reports invalid inputs.

## Statistical interpretation

Under a null in which independent non-tied paired block signs are equally likely
positive or negative, the number of positive signs is Binomial(n, 1/2). The
one-sided p-value is the exact sum of probabilities at or above the observed
number of positive signs. This tests sign frequency conditional on non-ties,
not mean returns, economic effect size, or persistence of alpha. No
normal approximation or fitted market model is needed for the computation.

For the family of m planned trials, use Holm's step-down adjustment. Sort
unadjusted p-values ascending; multiply each by the number of hypotheses
remaining at its rank, cap at one, and take a running maximum. Failed,
rejected, and insufficient-support trials retain a conservative value of
one in the family calculation; they do not earn a standalone p-value.
This protects against discarding unsuccessful trials to shrink the denominator.
Holm accommodates dependence **between hypotheses** if the individual p-values
are valid. It cannot repair invalid p-values from dependent block signs.
P-values and alpha are emitted as exact rational numerator/denominator pairs
of decimal integer strings; JavaScript number rounding cannot change them.

For a synthetic family of three trials including one failure, eight positive
signs give raw p = 1/256; Holm-adjusted p = 3/256. A balanced four-positive/
four-negative null gives raw p = 163/256. The tests verify exact tails against
enumeration and the adjustment against hand calculations. A common-shock
sign sequence with declared dependence yields no test, regardless of apparent
support; tied or tiny samples are unsupported.

Use the existing paired moving-block bootstrap for descriptive raw-return
uncertainty. This diagnostic is not a confidence interval, evidence of
independent out-of-sample performance, or certification of a tested family.
It does not estimate an effective independent trial count, compute DSR or
PBO/CSCV, or address undeclared searches across other families. Those remain
open. DSR needs reliable Sharpe, skewness, kurtosis and effective-trial
estimates under explicit distribution and serial-dependence assumptions;
PBO/CSCV needs a common candidate-return matrix and sufficient independent
slice information. Do not calculate them on tiny or selected pilot output.

References:

- Sture Holm (1979), *A Simple Sequentially Rejective Multiple Test
  Procedure*, Scandinavian Journal of Statistics 6(2), 65–70:
  https://doi.org/10.2307/4615733
- NIST Dataplot documentation, *Sign Test*:
  https://itl.nist.gov/div898/software/dataplot/refman1/auxillar/signtest.htm
