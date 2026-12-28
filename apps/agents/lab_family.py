"""Offline screening-family registration and trial accounting, not a promotion gate."""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from pathlib import Path
from typing import Any

from .lab_prereg import RUN, canonical, digest, hex_digest

PLAN = "qbt-lab-family-plan-v1"
LEDGER = "qbt-lab-family-ledger-v1"
REPORT = "qbt-lab-family-report-v1"
PHASES = ("train", "validation", "final")
OUTCOMES = ("completed", "failed", "rejected")
INVALIDATIONS = ("early_holdout_access", "material_plan_change", "unregistered_search", "lineage_overlap")
MAX_DOCUMENT = 2_000_000
MAX_TRIALS = 2_000
GIT_SHA = re.compile(r"[0-9a-f]{40}")


def fields(obj: Any, keys: tuple[str, ...], name: str) -> None:
    if not isinstance(obj, dict) or set(obj) != set(keys):
        raise ValueError(f"{name}: unexpected fields")


def reject_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON field")
        result[key] = value
    return result


def read(path: Path) -> dict[str, Any]:
    with path.open("rb") as stream:
        raw = stream.read(MAX_DOCUMENT + 1)
    if len(raw) > MAX_DOCUMENT:
        raise ValueError("document is too large")
    doc = json.loads(raw, object_pairs_hook=reject_duplicates)
    if not isinstance(doc, dict):
        raise ValueError("expected a JSON object")
    return doc


def identifier(value: Any) -> bool:
    return isinstance(value, str) and RUN.fullmatch(value) is not None


def validate_plan(plan: dict[str, Any]) -> None:
    fields(plan, ("schema", "family", "code_commit", "dataset_sha256", "selection_sha256", "windows", "trials"), "plan")
    if plan["schema"] != PLAN or not identifier(plan["family"]):
        raise ValueError("invalid plan schema or family ID")
    if not all(hex_digest(plan[key]) for key in ("dataset_sha256", "selection_sha256")):
        raise ValueError("plan must pin dataset and selection specification digests")
    commit = plan["code_commit"]
    if not isinstance(commit, str) or not GIT_SHA.fullmatch(commit):
        raise ValueError("plan must pin the full code commit")
    windows = plan["windows"]
    fields(windows, PHASES, "windows")
    previous_end = 0
    for phase in PHASES:
        bounds = windows[phase]
        if (
            not isinstance(bounds, list)
            or len(bounds) != 2
            or any(type(i) is not int for i in bounds)
            or not previous_end <= bounds[0] < bounds[1] <= 2**53 - 1
        ):
            raise ValueError("windows must be chronological, nonempty and nonoverlapping")
        previous_end = bounds[1]
    trials = plan["trials"]
    if not isinstance(trials, list) or not 1 <= len(trials) <= MAX_TRIALS:
        raise ValueError("invalid number of planned trials")
    seen: set[str] = set()
    for trial in trials:
        fields(trial, ("trial", "candidate_sha256", "seed", "dependence_group"), "trial")
        name, seed = trial["trial"], trial["seed"]
        if not identifier(name) or name in seen or not identifier(trial["dependence_group"]):
            raise ValueError("invalid or duplicate trial ID or dependence group")
        if not hex_digest(trial["candidate_sha256"]) or type(seed) is not int or not 0 <= seed < 2**64:
            raise ValueError("invalid candidate digest or seed")
        seen.add(name)


def review(
    plan: dict[str, Any], ledger: dict[str, Any], pin: str, *,
    previous_ledger: dict[str, Any] | None = None, previous_pin: str | None = None,
) -> dict[str, Any]:
    validate_plan(plan)
    actual = digest(canonical(plan))
    if not hex_digest(pin) or pin != actual:
        raise ValueError("plan does not match the independently retained digest")
    fields(ledger, ("schema", "plan_sha256", "screening_outcomes", "invalidation"), "ledger")
    if ledger["schema"] != LEDGER or ledger["plan_sha256"] != actual:
        raise ValueError("ledger does not match the frozen plan")
    invalidation = ledger["invalidation"]
    if invalidation is not None:
        fields(invalidation, ("reason", "evidence_sha256"), "invalidation")
        if invalidation["reason"] not in INVALIDATIONS or not hex_digest(invalidation["evidence_sha256"]):
            raise ValueError("invalid invalidation record")
    outcomes = ledger["screening_outcomes"]
    if not isinstance(outcomes, list) or len(outcomes) > MAX_TRIALS:
        raise ValueError("invalid screening outcome list")
    planned = {trial["trial"]: trial for trial in plan["trials"]}
    counts: Counter[str] = Counter()
    seen: dict[str, dict[str, Any]] = {}
    evidence_digests: set[str] = set()
    for item in outcomes:
        fields(item, ("trial", "outcome", "evidence_sha256"), "screening outcome")
        name = item["trial"]
        if not identifier(name) or name not in planned or name in seen:
            raise ValueError("unregistered or duplicate screening outcome; record an invalidated family instead")
        if item["outcome"] not in OUTCOMES or not hex_digest(item["evidence_sha256"]):
            raise ValueError("invalid screening outcome or evidence digest")
        counts[item["outcome"]] += 1
        seen[name] = item
        evidence_digests.add(item["evidence_sha256"])
    if (previous_ledger is None) != (previous_pin is None):
        raise ValueError("previous ledger and its expected digest must be supplied together")
    if previous_ledger is not None:
        if not hex_digest(previous_pin) or digest(canonical(previous_ledger)) != previous_pin:
            raise ValueError("previous ledger does not match the operator-supplied digest")
        # Validate that the pinned checkpoint is for this exact plan.
        review(plan, previous_ledger, pin)
        if previous_ledger["invalidation"] is not None and invalidation != previous_ledger["invalidation"]:
            raise ValueError("a prior invalidation cannot be cleared or changed")
        if any(seen.get(item["trial"]) != item for item in previous_ledger["screening_outcomes"]):
            raise ValueError("prior screening outcomes cannot be removed or changed")
    pending = sorted(planned.keys() - seen.keys())
    status = "invalidated" if invalidation else "incomplete" if pending else "screening_accounted"
    return {
        "schema": REPORT,
        "family": plan["family"],
        "plan_sha256": actual,
        "pin_source": "operator_supplied",
        "preregistration_binding_verified": False,
        "ledger_sha256": digest(canonical(ledger)),
        "previous_ledger_sha256": previous_pin,
        "ledger_continuity_checked": previous_ledger is not None,
        "unique_evidence_digests": len(evidence_digests),
        "reused_evidence_digest_references": len(outcomes) - len(evidence_digests),
        "trial_evidence_verified": False,
        "status": status,
        "planned_trials": len(planned),
        "unique_candidate_digests": len({trial["candidate_sha256"] for trial in planned.values()}),
        "declared_dependence_groups": len({trial["dependence_group"] for trial in planned.values()}),
        "effective_independent_trials": None,
        "outcomes": {kind: counts[kind] for kind in OUTCOMES},
        "pending_trials": pending,
        "invalidation": invalidation,
        "holdout_access_verified": False,
        "selection_adjusted_status": "not_computed",
        "screen_results_available": counts["completed"] > 0 and invalidation is None,
        "promotion_authorized": False,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="command", required=True)
    for name in ("freeze", "review"):
        mode = modes.add_parser(name)
        mode.add_argument("--plan", type=Path, required=True)
        if name == "review":
            mode.add_argument("--ledger", type=Path, required=True)
            mode.add_argument("--expected-plan-sha256", required=True)
            mode.add_argument("--previous-ledger", type=Path)
            mode.add_argument("--expected-previous-ledger-sha256")
    args = parser.parse_args()
    try:
        frozen = read(args.plan)
        if args.command == "freeze":
            validate_plan(frozen)
            sys.stdout.buffer.write(canonical(frozen))
            return 0
        previous = read(args.previous_ledger) if args.previous_ledger is not None else None
        result = review(
            frozen, read(args.ledger), args.expected_plan_sha256,
            previous_ledger=previous, previous_pin=args.expected_previous_ledger_sha256,
        )
        sys.stdout.buffer.write(canonical(result))
        return 0 if result["status"] == "screening_accounted" else 3
    except (OSError, ValueError, RecursionError) as exc:
        print(f"lab-family: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
