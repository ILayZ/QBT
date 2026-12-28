"""Conditional, offline multiplicity diagnostic for a frozen screening family."""

from __future__ import annotations

import argparse
import re
import sys
from decimal import Decimal
from fractions import Fraction
from math import comb
from pathlib import Path

from . import lab_family as family

DESIGN = "qbt-lab-sign-holm-design-v1"
EVIDENCE = "qbt-lab-sign-holm-evidence-v1"
REPORT = "qbt-lab-sign-holm-report-v1"
MIN_BLOCKS = 8
MAX_BLOCKS = 128
_AMOUNT = re.compile(r"-?(?:0|[1-9][0-9]{0,20})(?:\.[0-9]{1,12})?")
_PROBABILITY = re.compile(r"0\.[0-9]{1,12}")


def _ratio(p: Fraction) -> dict:
    return {"numerator": str(p.numerator), "denominator": str(p.denominator)}


def _sign_tail(positive: int, n: int) -> Fraction:
    # Under the conditional fair-sign null on independent non-tied blocks.
    return Fraction(sum(comb(n, k) for k in range(positive, n + 1)), 2**n)


def _holm(pvalues: dict[str, Fraction]) -> dict[str, Fraction]:
    # Use exact rationals. A running maximum makes adjusted results monotone.
    adjusted = {}
    previous = Fraction(0)
    for prior_count, (trial, raw) in enumerate(sorted(pvalues.items(), key=lambda item: (item[1], item[0]))):
        previous = min(Fraction(1), max(previous, (len(pvalues) - prior_count) * raw))
        adjusted[trial] = previous
    return adjusted


def _validate_design(plan: dict, design: dict) -> Fraction:
    family.fields(design, (
        "schema", "method", "metric", "phase", "alpha", "blocks", "block_dependence",
        "assumption_review_sha256", "selection_rule_sha256",
    ), "design")
    if (
        design["schema"] != DESIGN or design["method"] != "one_sided_sign_holm"
        or design["metric"] != "paired_twr_advantage_vs_dca" or design["phase"] != "validation"
        or not family.hex_digest(design["selection_rule_sha256"])
    ):
        raise ValueError("unsupported diagnostic design")
    alpha = design["alpha"]
    if not isinstance(alpha, str) or not _PROBABILITY.fullmatch(alpha) or Fraction(alpha) <= 0:
        raise ValueError("alpha must be a positive fixed-point probability below one")
    dependence = design["block_dependence"]
    if dependence not in ("independent_assumed", "known_dependent", "unresolved"):
        raise ValueError("invalid block dependence declaration")
    if dependence == "independent_assumed":
        if not family.hex_digest(design["assumption_review_sha256"]):
            raise ValueError("independence assumption requires a pinned review")
    elif design["assumption_review_sha256"] is not None:
        raise ValueError("no assumption receipt for unsupported independence")
    blocks = design["blocks"]
    if not isinstance(blocks, list) or not 1 <= len(blocks) <= MAX_BLOCKS:
        raise ValueError("invalid number of blocks")
    prior_end, final_end = plan["windows"]["validation"]
    for block in blocks:
        if (
            not isinstance(block, list) or len(block) != 2 or any(type(i) is not int for i in block)
            or not prior_end <= block[0] < block[1] <= final_end
        ):
            raise ValueError("blocks must be ordered, disjoint and within validation bounds")
        prior_end = block[1]
    if family.digest(family.canonical(design)) != plan["selection_sha256"]:
        raise ValueError("design does not match the frozen selection digest")
    return Fraction(alpha)


def _evidence_by_trial(plan_pin: str, ledger: dict, design: dict, evidence: dict) -> dict[str, list[Decimal]]:
    family.fields(evidence, ("schema", "plan_sha256", "trials"), "sign evidence")
    if evidence["schema"] != EVIDENCE or evidence["plan_sha256"] != plan_pin:
        raise ValueError("evidence does not match the frozen family")
    rows = evidence["trials"]
    expected = {item["trial"]: item["evidence_sha256"] for item in ledger["screening_outcomes"]
                if item["outcome"] == "completed"}
    if not isinstance(rows, list) or len(rows) != len(expected):
        raise ValueError("evidence must include every completed trial, and only completed trials")
    values = {}
    for row in rows:
        family.fields(row, ("trial", "plan_sha256", "differences"), "trial evidence")
        trial = row["trial"]
        if not family.identifier(trial) or trial not in expected or trial in values:
            raise ValueError("unexpected or repeated trial evidence")
        if row["plan_sha256"] != plan_pin or family.digest(family.canonical(row)) != expected[trial]:
            raise ValueError("trial evidence digest mismatch")
        differences = row["differences"]
        if not isinstance(differences, list) or len(differences) != len(design["blocks"]):
            raise ValueError("all completed trials must use the same frozen blocks")
        if not all(isinstance(value, str) and _AMOUNT.fullmatch(value) for value in differences):
            raise ValueError("differences must be bounded finite fixed-point strings")
        values[trial] = [Decimal(value) for value in differences]
    return values


def diagnostic(plan: dict, ledger: dict, pin: str, design: dict, evidence: dict) -> dict:
    """Raw block signs and exact Holm adjustment; never certifies independence."""
    family_report = family.review(plan, ledger, pin)
    alpha = _validate_design(plan, design)
    base = {
        "schema": REPORT, "plan_sha256": pin, "ledger_sha256": family_report["ledger_sha256"],
        "design_sha256": plan["selection_sha256"],
        "phase": "validation", "metric": design["metric"], "method": design["method"],
        "alpha": _ratio(alpha), "block_count": len(design["blocks"]),
        "family_size": family_report["planned_trials"],
        "block_dependence": design["block_dependence"],
        "assumption_review_sha256": design["assumption_review_sha256"],
        "selection_rule_sha256": design["selection_rule_sha256"],
        "ledger_continuity_checked": family_report["ledger_continuity_checked"],
        "independent_blocks_verified": False, "pvalue_assumptions_verified": False,
        "preregistration_binding_verified": False, "metric_provenance_verified": False,
        "holdout_access_verified": False, "promotion_authorized": False,
        "dsr": None, "pbo": None,
    }
    if family_report["status"] != "screening_accounted":
        return {**base, "status": "unavailable", "reason": family_report["status"],
                "tested_trials": 0, "trials": []}
    supplied = _evidence_by_trial(pin, ledger, design, evidence)
    base["evidence_sha256"] = family.digest(family.canonical(evidence))
    if design["block_dependence"] != "independent_assumed":
        return {**base, "status": "unavailable", "reason": "block_dependence_not_supported",
                "tested_trials": 0, "trials": []}
    outcomes = {item["trial"]: item["outcome"] for item in ledger["screening_outcomes"]}
    results, pvalues = {}, {}
    for candidate in plan["trials"]:
        trial = candidate["trial"]
        result = {"trial": trial, "outcome": outcomes[trial], "raw_p": None, "holm_p": None,
                  "positive_blocks": None, "negative_blocks": None, "tied_blocks": None,
                  "conditional_reject": None}
        # Preserve *all* planned trials in the family denominator, including
        # rejected/failed trials and completed trials with insufficient signs.
        pvalues[trial] = Fraction(1)
        if trial not in supplied:
            result["status"] = "not_tested"
        else:
            positives = sum(value > 0 for value in supplied[trial])
            negatives = sum(value < 0 for value in supplied[trial])
            n = positives + negatives
            result.update(positive_blocks=positives, negative_blocks=negatives,
                          tied_blocks=len(supplied[trial]) - n)
            if n < MIN_BLOCKS:
                result["status"] = "insufficient_non_tied_blocks"
            else:
                pvalues[trial] = _sign_tail(positives, n)
                result["raw_p"] = _ratio(pvalues[trial])
                result["status"] = "conditional"
        results[trial] = result
    adjusted = _holm(pvalues)
    for trial, result in results.items():
        if result["status"] == "conditional":
            result["holm_p"] = _ratio(adjusted[trial])
            result["conditional_reject"] = adjusted[trial] <= alpha
    return {
        **base,
        "status": "conditional_diagnostic" if any(r["status"] == "conditional" for r in results.values())
        else "unavailable",
        "reason": None if any(r["status"] == "conditional" for r in results.values())
        else "no_testable_trials",
        "tested_trials": sum(r["status"] == "conditional" for r in results.values()),
        "trials": list(results.values()),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("plan", "ledger", "design", "evidence"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--expected-plan-sha256", required=True)
    args = parser.parse_args()
    try:
        result = diagnostic(
            family.read(args.plan), family.read(args.ledger), args.expected_plan_sha256,
            family.read(args.design), family.read(args.evidence),
        )
        sys.stdout.buffer.write(family.canonical(result))
        return 0 if result["status"] == "conditional_diagnostic" else 3
    except (OSError, ValueError, RecursionError) as error:
        print(f"lab-multiplicity: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
