"""Evaluate a trusted hosted report and independently attributed GitHub reviews."""
import json
from datetime import timedelta

from check_pr_evidence import MAX_AGE, expect, object_keys, stamp, text

SCHEMA = "qbt.pr-evidence-gate.v1"
EXCEPTION = "qbt.pr-regression-exception.v1"
FENCE = "```qbt-evidence-exception"
MARKER = f"\n\n{FENCE}\n"
ASSOCIATIONS = {"OWNER", "MEMBER", "COLLABORATOR"}
DECISIVE = {"APPROVED", "CHANGES_REQUESTED", "DISMISSED"}
REASON_CODES = {"not_a_bug_fix", "not_reproducible_in_ci"}
CONTEXT = ("repository", "pull_request", "base_sha", "head_sha", "tested_sha")


def account_id(value):
    return type(value) is int and 0 < value < 2**63


def reviewer_ids(raw):
    """Parse IDs from a maintainer-controlled Actions variable, never PR data."""
    expect(isinstance(raw, str) and len(raw) <= 1024, "invalid trusted reviewer configuration")
    if raw == "":
        return frozenset()
    values = json.loads(raw)
    expect(isinstance(values, list) and 0 < len(values) <= 32 and all(account_id(v) for v in values)
           and len(set(values)) == len(values), "invalid trusted reviewer configuration")
    return frozenset(values)


def contributor_ids(pr_row, commits, head):
    """Reject truncated or unattributed commit metadata instead of guessing independence."""
    author = pr_row["user"]["id"]
    count = pr_row["commits"]
    expect(account_id(author) and type(count) is int and 0 < count <= 250
           and len(commits) == count and len({c["sha"] for c in commits}) == count
           and commits[-1]["sha"] == head, "incomplete contributor metadata")
    ids = {author}
    for commit in commits:
        for role in ("author", "committer"):
            who = commit.get(role) or {}
            expect(account_id(who.get("id")), "unattributed PR contributor")
            ids.add(who["id"])
    return ids


def _prose_ok(prose):
    return bool(prose.strip()) and all(c.isprintable() or c in "\n\t" for c in prose)


def _exception(body, context, approved_at, now):
    if not isinstance(body, str):
        return None, None
    normalized = body.replace("\r\n", "\n").replace("\r", "\n").rstrip()
    if FENCE not in normalized:
        return None, None
    if len(normalized) > 16000:
        return None, "exception_body_too_large"
    parts = normalized.split(MARKER)
    if len(parts) != 2:
        return None, "invalid_exception_block"
    prose, block = parts
    if not _prose_ok(prose) or not block.endswith("\n```"):
        return None, "invalid_exception_block"

    def unique(items):
        result = dict(items)
        expect(len(result) == len(items), "duplicate_exception_fields")
        return result

    try:
        value = json.loads(block[:-4], object_pairs_hook=unique)
    except ValueError as exc:
        code = str(exc) if str(exc) == "duplicate_exception_fields" else "invalid_exception_json"
        return None, code
    except RecursionError:
        return None, "invalid_exception_json"

    try:
        object_keys(value, "schema repository pull_request base_sha head_sha tested_sha requirement "
                    "reason_code rationale expires_at", "exception")
    except ValueError:
        return None, "invalid_exception_block"

    if not (value["schema"] == EXCEPTION and value["requirement"] == "baseline-regression"
            and type(value["pull_request"]) is int and all(value[k] == context[k] for k in CONTEXT)):
        return None, "exception_scope_mismatch"
    if not (isinstance(value["reason_code"], str) and value["reason_code"] in REASON_CODES
            and text(value["rationale"]) and value["rationale"].strip() == value["rationale"]):
        return None, "invalid_exception_reason"
    try:
        expires = stamp(value["expires_at"])
        expect(approved_at <= now < expires <= approved_at + timedelta(hours=24), "invalid_exception_expiry")
    except ValueError:
        return None, "invalid_exception_expiry"
    # Record only structured fields. Approval comments are public and remain in GitHub as audit sources.
    return value, None


def policy_reviews(reviews, allowed_ids, excluded_ids):
    """Project only policy-relevant review fields for an in-memory freshness comparison."""
    relevant = {}
    for review in reviews:
        user = review.get("user") or {}
        who = user.get("id")
        if not account_id(who) or who not in allowed_ids or who in excluded_ids:
            continue
        if review.get("state") not in DECISIVE:
            continue
        review_id = review.get("id")
        expect(account_id(review_id) and review_id not in relevant, "invalid or duplicate review ID")
        relevant[review_id] = (
            who, user.get("type"), review.get("author_association"), review.get("state"),
            review.get("submitted_at"), review.get("commit_id"), review.get("body"),
            review.get("last_edited_at"), review.get("editor_id"),
        )
    return relevant


def blocked_gate(report, *, blockers, now):
    """Emit a fail-closed blocked gate while retaining the verified CI snapshot and report."""
    context = {k: report[k] for k in CONTEXT}
    ci_blockers = [row["id"] for row in report["requirements"] if row["status"] not in {"verified", "not_applicable"}]
    all_blockers = sorted(set(ci_blockers) | set(blockers))
    return {
        "schema": SCHEMA, **context, "risk": report["risk"], "evaluated_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "verdict": "blocked", "blockers": all_blockers, "independent_reviews": [],
        "exceptions_applied": [], "rejected_exceptions": [],
    }


def verdict(report, *, reviews, excluded_ids, allowed_ids, now):
    """Produce a verdict; only the default-branch observer may populate these trusted inputs."""
    context = {k: report[k] for k in CONTEXT}
    risk = report["risk"]
    blockers = [row["id"] for row in report["requirements"] if row["status"] not in {"verified", "not_applicable"}]
    approvals, exceptions, rejected = [], [], []
    if risk == "high":
        latest = {}
        for review in reviews:
            user = review.get("user") or {}
            who = user.get("id")
            if (not account_id(who) or who not in allowed_ids or who in excluded_ids or user.get("type") != "User"
                    or review.get("author_association") not in ASSOCIATIONS or review.get("state") not in DECISIVE):
                continue
            review_id = review.get("id")
            expect(account_id(review_id), "invalid review ID")
            submitted = stamp(review.get("submitted_at"))
            expect(submitted <= now, "review submitted after evidence capture")
            order = (submitted, review_id)
            if who not in latest or order > latest[who][0]:
                latest[who] = order, review
        for who, ((submitted, review_id), review) in latest.items():
            state = review["state"]
            if state == "CHANGES_REQUESTED":
                blockers.append("changes-requested")
                continue
            if (state != "APPROVED" or review["commit_id"] != context["head_sha"]
                    or submitted < now - MAX_AGE):
                continue
            receipt = {"review_id": review_id, "reviewer_id": who,
                       "head_sha": review["commit_id"], "submitted_at": review["submitted_at"]}
            approvals.append(receipt)
            exception, rejection = _exception(review.get("body"), context, submitted, now)
            if exception is not None and review.get("last_edited_at") is not None:
                editor = review.get("editor_id")
                if not account_id(editor):
                    exception, rejection = None, "review_edit_unattributed"
                elif editor != who:
                    exception, rejection = None, "review_edited_by_other"
            if exception is not None:
                exceptions.append({**exception, **receipt})
            elif rejection is not None:
                rejected.append({"review_id": review_id, "reviewer_id": who, "reason": rejection})
        if not approvals:
            blockers.append("independent-review")
        if not exceptions:
            blockers.append("baseline-regression")
    return {
        "schema": SCHEMA, **context, "risk": risk, "evaluated_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "verdict": "blocked" if blockers else "eligible",
        "blockers": sorted(set(blockers)), "independent_reviews": sorted(approvals, key=lambda x: x["review_id"]),
        "exceptions_applied": sorted(exceptions, key=lambda x: x["review_id"]) if not blockers else [],
        "rejected_exceptions": sorted(rejected, key=lambda x: x["review_id"]),
    }
