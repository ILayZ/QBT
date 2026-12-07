"""Inspect a paper session or take an explicit, audited operator action."""

import argparse
import json
import os
import sys
from uuid import uuid4

from .alpaca import AlpacaPaper
from .runtime import TERMINAL, GuardError, LeaseLost, PaperRuntime, _identifier
from .venue_contract import VenueError


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--session", required=True, help="existing dedicated paper runtime session")
    parser.add_argument("--confirm-paper-only", action="store_true", required=True)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("status")
    for action in ("cancel", "pause", "resume"):
        command = commands.add_parser(action)
        command.add_argument("--operator", required=True, help="non-secret operator identifier for the journal")
        if action == "cancel":
            command.add_argument("client_order_id")
    args = parser.parse_args(argv)
    try:
        import psycopg
    except ImportError:
        print("paper operator: PostgreSQL driver required", file=sys.stderr)
        return 2
    try:
        runtime = PaperRuntime(os.environ["QBT_AGENTS_DSN"])
        if args.action == "status":
            print(json.dumps(runtime.status(args.session), default=str, sort_keys=True))
            return 0
        actor = _identifier(args.operator)
        owner = "operator-" + uuid4().hex
        lease = runtime.claim(args.session, owner, ttl_seconds=180)
        try:
            if args.action in ("pause", "resume"):
                runtime.operator_set_paused(lease, args.action == "pause", operator=actor)
                print(json.dumps({"session": args.session, "paused": args.action == "pause"}))
                return 0
            cid = _identifier(args.client_order_id)
            session = runtime.status(args.session)
            order = next((row for row in session["orders"] if row["client_id"] == cid), None)
            if order is None or order["state"] == "uncertain":
                raise GuardError("reconcile dispatch before canceling")
            venue = None
            if order["state"] not in ("queued", *TERMINAL):
                account = session["config"].get("paper_account_id")
                if not account:
                    raise GuardError("operator must pin the paper account to the session")
                venue = AlpacaPaper(os.environ["QBT_ALPACA_PAPER_KEY"], os.environ["QBT_ALPACA_PAPER_SECRET"],
                                    expected_account_id=account)
            confirmed = runtime.cancel_order(lease, cid, venue, operator=actor)
            state = next(row["state"] for row in runtime.status(args.session)["orders"] if row["client_id"] == cid)
            print(json.dumps({"client_order_id": cid, "state": state, "canceled": confirmed}))
            return 0 if confirmed else 3
        finally:
            try:
                runtime.release(lease)
            except LeaseLost:
                pass
    except (OSError, KeyError, TypeError, ValueError, GuardError, VenueError, psycopg.Error) as error:
        print(f"paper operator: {type(error).__name__}; no successful action confirmed", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
