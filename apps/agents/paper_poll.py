"""Explicit, bounded Alpaca Paper operator entry point (one tick by default)."""

import argparse
import json
import os
import time
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

from .alpaca import AlpacaMarketData, AlpacaPaper
from .cycle import ACTIVE, CycleResult, DecisionInput, PaperBalances, RiskLimits, run_cycle
from .model_gateway import ModelConfig, ModelGateway
from .paper import Bar, DecisionProvider, load_json
from .runtime import GuardError, Lease, LeaseLost, PaperRuntime
from .venue_contract import VenueError


def poll_once(
    runtime: PaperRuntime, lease: Lease, venue: AlpacaPaper, source: AlpacaMarketData,
    provider: DecisionProvider, *, max_weight: Decimal, now=None,
) -> CycleResult:
    """Pull one trusted closed bar and quote, then run one guarded paper cycle."""
    clock = datetime.now(timezone.utc) if now is None else now
    session = runtime.status(lease.session_id)
    cfg = session["config"]
    if not cfg.get("paper_account_id") or venue.paper_account_id != cfg["paper_account_id"]:
        raise GuardError("operator must pin the paper account to the session")
    symbol = cfg["symbol"]

    # Finish venue reconciliation before reading account balances; do it even
    # when the market-data or exchange-clock endpoints are temporarily down.
    runtime.reconcile(lease, venue)
    session = runtime.status(lease.session_id)
    pending = any(order["state"] in ACTIVE for order in session["orders"])
    if session["paused"]:
        if session["pause_reason"] == "balance_mismatch" and not pending:
            try:
                cap = venue.probe(symbol)
                position = venue.available_position(symbol)
            except VenueError:
                return CycleResult("waiting", "paper_or_market_data_unavailable")
            if cap.account_id != cfg["paper_account_id"]:
                raise GuardError("paper-account identity does not match the session")
            if runtime.reconcile_balances(lease, cap.cash, position):
                # Verification makes manual resume possible; never auto-resume.
                return CycleResult("waiting", "balance_reconciled")
        return CycleResult("waiting", "paused")
    if pending:
        return CycleResult("waiting", "outbox_or_order_pending")
    try:
        if "/" not in symbol and not venue.equity_market_open():
            return CycleResult("waiting", "market_closed")
        cap = venue.probe(symbol)
        page = source.fetch_closed_bars(
            symbol, timeframe="1Min", start=clock - timedelta(minutes=5), end=clock, as_of=clock,
        )
        if page.next_page_token or not page.bars:
            return CycleResult("waiting", "incomplete_market_data")
        last = page.bars[-1]
        q = source.latest_quote(symbol)
        limits = RiskLimits(max_weight, cap.rules.quantity_step, cap.rules.tick_for(q.ask))
        position = venue.available_position(symbol)
    except VenueError:
        return CycleResult("waiting", "paper_or_market_data_unavailable")
    market = DecisionInput(
        symbol, Bar(last.end, last.open, last.close), int(last.end.timestamp() // 60),
        q.ask, q.bid, q.timestamp, True,
    )
    return run_cycle(runtime, lease, venue, provider, market,
                     PaperBalances(cap.account_id, cap.cash, position), limits)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--session", required=True, help="existing dedicated paper runtime session")
    parser.add_argument("--model-config", type=Path, required=True, help="nonsecret ModelConfig JSON")
    parser.add_argument("--max-weight", type=Decimal, required=True)
    parser.add_argument("--ticks", type=int, default=1, help="bounded run; one paper poll by default")
    parser.add_argument("--interval-seconds", type=int, default=60, help="delay between polls, 30 to 3600 seconds")
    parser.add_argument("--confirm-paper-only", action="store_true", required=True)
    args = parser.parse_args()
    try:
        if not args.max_weight.is_finite() or not 0 <= args.max_weight <= 1:
            raise ValueError
        if not 1 <= args.ticks <= 20_160 or not 30 <= args.interval_seconds <= 3600:
            raise ValueError
        runtime = PaperRuntime(os.environ["QBT_AGENTS_DSN"])
        config = runtime.status(args.session)["config"]
        account = config.get("paper_account_id")
        if not account:
            raise GuardError
        model = ModelConfig(**load_json(args.model_config.read_text(encoding="utf-8")))
        gateway = ModelGateway(model, os.environ["QBT_MODEL_KEY"])
        venue = AlpacaPaper(os.environ["QBT_ALPACA_PAPER_KEY"], os.environ["QBT_ALPACA_PAPER_SECRET"],
                            expected_account_id=account)
        source = AlpacaMarketData(key_id=os.environ.get("QBT_ALPACA_DATA_KEY"),
                                  secret=os.environ.get("QBT_ALPACA_DATA_SECRET"))
        owner = "paper-" + uuid4().hex
        for i in range(args.ticks):
            lease = runtime.claim(args.session, owner, ttl_seconds=180)
            try:
                result = poll_once(runtime, lease, venue, source, gateway, max_weight=args.max_weight)
                print(json.dumps(asdict(result)), flush=True)
            finally:
                try:
                    runtime.release(lease)
                except LeaseLost:
                    pass
            if i + 1 < args.ticks:
                time.sleep(args.interval_seconds)
    except (OSError, KeyError, TypeError, ValueError, GuardError, VenueError):
        parser.exit(2, "Paper cycle not completed. Check private configuration, credentials or runtime state.\n")


if __name__ == "__main__":
    main()
