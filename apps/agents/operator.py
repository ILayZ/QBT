"""Inspect a paper session or take an explicit, audited operator action."""

import argparse
import json
import os
import sys
from datetime import timezone
from uuid import uuid4

from .alpaca import AlpacaPaper
from .paper import hash_bytes, json_bytes, verify_digest
from .runtime import (
    MAX_HISTORY_PAGE,
    TERMINAL,
    ControlPathUnavailable,
    GuardError,
    LeaseLost,
    PaperRuntime,
    _identifier,
    classify_database_error,
)
from .venue_contract import VenueError

# Exit codes: 0 confirmed, 2 invalid use or declined, 3 not confirmed and
# safe to retry or reconcile (including a bounded database wait, #277).
EXIT_RETRYABLE = 3


def _find_order(runtime: PaperRuntime, sid: str, cid: str) -> dict:
    # One indexed lookup; never load the whole order history to find one ID.
    order = runtime.order(sid, cid)
    if order is None:
        raise GuardError("unknown order")
    return order


def _page_size(text: str) -> int:
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError("page size must be an integer") from None
    if not 1 <= value <= MAX_HISTORY_PAGE:
        raise argparse.ArgumentTypeError(f"page size must be 1..{MAX_HISTORY_PAGE}")
    return value


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--session", required=True, help="existing dedicated paper runtime session")
    parser.add_argument("--confirm-paper-only", action="store_true", required=True)
    commands = parser.add_subparsers(dest="action", required=True)
    status = commands.add_parser("status", help="session state, order history and the oldest active order")
    status.add_argument("--limit", type=_page_size,
                        help=f"page the order history: at most this many orders (1..{MAX_HISTORY_PAGE})")
    status.add_argument("--after", metavar="CLIENT_ORDER_ID",
                        help="continue history after this client order ID (the previous next_after)")
    commands.add_parser("model-budget", help="read durable model reservation and receipt totals")
    model_evidence = commands.add_parser(
        "model-recovery-evidence", help="inspect anomalous model reservations without changing their state",
    )
    model_evidence.add_argument("--limit", type=_page_size, default=100)
    model_evidence.add_argument("--after", type=int, default=0, metavar="JOURNAL_SEQ")
    journal = commands.add_parser("journal", help="fingerprint the durable journal through a sequence number")
    journal.add_argument("--through-seq", type=int)
    journal.add_argument("--expected-sha256")
    for action in ("cancel", "reconcile", "resolve-unsent", "pause", "resume"):
        command = commands.add_parser(action)
        command.add_argument("--operator", required=True, help="non-secret operator identifier for the journal")
        if action == "cancel":
            command.add_argument("client_order_id")
            mode = command.add_mutually_exclusive_group(required=True)
            mode.add_argument("--dry-run", action="store_true", help="inspect only; no lease, write or venue call")
            mode.add_argument("--confirm-cancel", metavar="CLIENT_ORDER_ID", help="repeat this exact order ID")
        elif action in ("reconcile", "resolve-unsent"):
            command.add_argument("client_order_id")
            if action == "resolve-unsent":
                command.add_argument("--confirm-unsent", required=True, metavar="CLIENT_ORDER_ID",
                                     help="repeat this exact order ID")
    args = parser.parse_args(argv)
    try:
        import psycopg
    except ImportError:
        print("paper operator: PostgreSQL driver required", file=sys.stderr)
        return 2
    try:
        runtime = PaperRuntime(os.environ["QBT_AGENTS_DSN"])
        if args.action == "status":
            if args.after is not None and args.limit is None:
                raise GuardError("--after requires --limit")
            page = {} if args.limit is None else {"limit": args.limit, "after": args.after}
            print(json.dumps(runtime.status(args.session, **page), default=str, sort_keys=True))
            return 0
        if args.action == "model-budget":
            print(json.dumps(runtime.model_budget_status(args.session), sort_keys=True))
            return 0
        if args.action == "model-recovery-evidence":
            evidence = runtime.model_recovery_evidence(args.session, limit=args.limit, after=args.after)
            print(json.dumps(evidence, sort_keys=True))
            return 0
        if args.action == "journal":
            if args.expected_sha256 is not None and args.through_seq is None:
                raise GuardError("verification requires the externally recorded --through-seq")
            rows = runtime.journal(args.session, through_seq=args.through_seq)
            through = args.through_seq if args.through_seq is not None else (rows[-1]["seq"] if rows else 0)
            prefix = [row for row in rows if row["seq"] <= through]
            if through <= 0 or not prefix or prefix[-1]["seq"] != through:
                raise GuardError("journal checkpoint sequence missing")
            snapshot = {
                "version": 1, "session": args.session, "through_seq": through,
                "events": [{**row, "recorded_at": row["recorded_at"].astimezone(timezone.utc).isoformat()}
                           for row in prefix],
            }
            contents = json_bytes(snapshot)
            verify_digest(contents, args.expected_sha256)
            print(json.dumps({"through_seq": through, "events": len(prefix), "sha256": hash_bytes(contents)}))
            return 0
        actor = _identifier(args.operator)
        if args.action in ("pause", "resume"):
            runtime.operator_set_paused(args.session, args.action == "pause", operator=actor)
            print(json.dumps({"session": args.session, "paused": args.action == "pause"}))
            return 0
        cid = _identifier(args.client_order_id)
        if args.action == "cancel" and args.dry_run:
            order = _find_order(runtime, args.session, cid)
            state = order["state"]
            action = ("noop" if state in TERMINAL else "blocked" if state == "uncertain" or order["reconcile_needed"]
                      else "local_cancel" if state == "queued" else "venue_cancel")
            print(json.dumps({"client_order_id": cid, "state": state, "dry_run": True, "action": action}))
            return 0
        if args.action == "cancel" and args.confirm_cancel != cid:
            raise GuardError("confirmation must match the order identifier")
        if args.action == "resolve-unsent" and args.confirm_unsent != cid:
            raise GuardError("confirmation must match the order identifier")
        owner = "operator-" + uuid4().hex
        lease = runtime.claim(args.session, owner, ttl_seconds=180)
        try:
            if args.action == "resolve-unsent":
                print(json.dumps(runtime.operator_resolve_unsent(lease, cid, operator=actor)))
                return 0
            session = runtime.active_status(args.session)
            order = _find_order(runtime, args.session, cid)
            if (args.action == "cancel" and order["state"] not in TERMINAL
                    and (order["state"] == "uncertain" or order["reconcile_needed"])):
                raise GuardError("reconcile dispatch before canceling")
            venue = None
            check_resolved = (args.action == "reconcile" and order["state"] == "canceled"
                              and order["cancel_reason"] == "never_authorized" and not order["reconcile_needed"])
            if order["state"] not in ("queued", *TERMINAL) or check_resolved:
                account = session["config"].get("paper_account_id")
                if not account:
                    raise GuardError("operator must pin the paper account to the session")
                venue = AlpacaPaper(os.environ["QBT_ALPACA_PAPER_KEY"], os.environ["QBT_ALPACA_PAPER_SECRET"],
                                    expected_account_id=account)
            if args.action == "reconcile":
                summary = runtime.operator_reconcile_order(lease, cid, venue, operator=actor)
                print(json.dumps(summary))
                return 0 if summary["confirmed"] else 3
            result = runtime.operator_cancel_order(lease, cid, venue, operator=actor)
            print(json.dumps({"client_order_id": cid, "state": result.state, "canceled": result.canceled,
                              "outcome": result.outcome}))
            return 0 if result.confirmed else 3
        finally:
            try:
                runtime.release(lease)
            except LeaseLost:
                pass
    except (ControlPathUnavailable, psycopg.OperationalError) as error:
        retryable = classify_database_error(error)
        if retryable is None:
            print(f"paper operator: {type(error).__name__}; no successful action confirmed", file=sys.stderr)
            return 2
        if args.action == "pause":
            # Never include a paused flag here: a failed request did not confirm
            # the durable state, and another operator could have changed it.
            print(json.dumps({
                "session": args.session, "action": "pause", "outcome": "unconfirmed",
                "reason": retryable.reason, "retryable": True,
            }))
            print(f"paper operator: {retryable.error_class}; pause unconfirmed; "
                  "check status before retrying", file=sys.stderr)
            return EXIT_RETRYABLE
        # Lock wait, statement timeout or connection failure: the failed step
        # confirmed nothing. Retry; for a cancel, reconcile before retrying.
        print(f"paper operator: {retryable.error_class} ({retryable.reason}, retryable); "
              "no successful action confirmed", file=sys.stderr)
        return EXIT_RETRYABLE
    except (OSError, KeyError, TypeError, ValueError, GuardError, VenueError, psycopg.Error) as error:
        print(f"paper operator: {type(error).__name__}; no successful action confirmed", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
