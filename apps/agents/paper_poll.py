"""Explicit, bounded Alpaca Paper operator entry point (one tick by default)."""

import argparse
import json
import os
import time
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from inspect import signature
from pathlib import Path
from uuid import uuid4

from .alpaca import AlpacaMarketData, AlpacaPaper
from .cycle import ACTIVE, CycleResult, DecisionInput, InvalidObservation, PaperBalances, RiskLimits, run_cycle
from .model_gateway import ModelConfig, ModelGateway
from .paper import Bar, DecisionProvider, load_json
from .runtime import (
    ControlPathUnavailable,
    GuardError,
    Lease,
    LeaseLost,
    LockWaitTimeout,
    PaperRuntime,
    restart_braked,
)
from .venue_contract import VenueAccountMismatch, VenueRejected, VenueUnavailable

EXIT_CONFIG = 2
EXIT_UNHEALTHY = 3
EXIT_SOFTWARE = 4


def poll_once(
    runtime: PaperRuntime, lease: Lease, venue: AlpacaPaper, source: AlpacaMarketData,
    provider: DecisionProvider, *, max_weight: Decimal, now=None,
) -> CycleResult:
    """Pull one trusted closed bar and quote, then run one guarded paper cycle."""
    clock = datetime.now(timezone.utc) if now is None else now
    # Active orders only: a poll must not read the session's full order history.
    session = runtime.active_status(lease.session_id)
    cfg = session["config"]
    if not cfg.get("paper_account_id") or venue.paper_account_id != cfg["paper_account_id"]:
        raise GuardError("operator must pin the paper account to the session")
    symbol = cfg["symbol"]

    # Finish venue reconciliation before reading account balances; do it even
    # when the market-data or exchange-clock endpoints are temporarily down.
    runtime.reconcile(lease, venue)
    session = runtime.active_status(lease.session_id)
    pending = any(order["state"] in ACTIVE for order in session["active_orders"])
    if session["paused"]:
        if session["pause_reason"] == "balance_mismatch" and not pending:
            try:
                cap = venue.probe(symbol)
                position = venue.available_position(symbol)
            except VenueAccountMismatch:
                runtime.quarantine_account_mismatch(lease)
                return CycleResult("waiting", "venue_mismatch")
            except VenueUnavailable:
                return _unavailable()
            if cap.account_id != cfg["paper_account_id"]:
                raise GuardError("paper-account identity does not match the session")
            matched = runtime.reconcile_balances(lease, cap.cash, position)
            if matched and not restart_braked(session):
                # Verification makes manual resume possible; never auto-resume.
                return CycleResult("waiting", "balance_reconciled")
        if restart_braked(session):
            return CycleResult("waiting", "repeated_failures")
        if session["pause_reason"] == "venue_mismatch":
            return CycleResult("waiting", "venue_mismatch")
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
    except VenueAccountMismatch:
        runtime.quarantine_account_mismatch(lease)
        return CycleResult("waiting", "venue_mismatch")
    except VenueUnavailable:
        return _unavailable()
    market = DecisionInput(
        symbol, Bar(last.end, last.open, last.close), int(last.end.timestamp() // 60),
        q.ask, q.bid, q.timestamp, True,
    )
    return run_cycle(runtime, lease, venue, provider, market,
                     PaperBalances(cap.account_id, cap.cash, position), limits)


_BOUNDED_WAIT_MESSAGES = {
    "lock_timeout": "Paper session row stayed locked past the wait bound; next tick will retry.",
    "statement_timeout": "Database statement exceeded its time bound; next tick will retry.",
    "connection_failed": "Database connection failed; next tick will retry.",
    "database_unavailable": "Database unavailable; next tick will retry.",
}


def _unavailable() -> CycleResult:
    return CycleResult("waiting", "paper_or_market_data_unavailable", error_class="VenueUnavailable")


def _problem(tick, error_class, safe_message, *, failures=None):
    event = {"tick": tick, "event": "tick_error", "error_class": error_class, "safe_message": safe_message}
    if failures is not None:
        event["consecutive_failures"] = failures
    return event


def _tick(runtime, session_id, owner, venue, source, provider, max_weight, operational_error):
    lease = runtime.claim(session_id, owner, ttl_seconds=180)
    try:
        result = poll_once(runtime, lease, venue, source, provider, max_weight=max_weight)
    except Exception:
        try:
            runtime.release(lease)
        except (LeaseLost, operational_error):
            # Preserve the primary failure. If release could not commit, the
            # old lease expires normally and the next tick must claim anew.
            pass
        raise
    try:
        runtime.release(lease)
    except LeaseLost:
        pass
    return result


def run_polls(runtime, session_id, venue, source, provider, *, max_weight, ticks, interval_seconds,
              max_consecutive_failures=5, sleeper=time.sleep, emit=print):
    """Run bounded, independently fenced ticks. Failed ticks are never replayed."""
    from psycopg import OperationalError

    try:
        with runtime.worker_run(session_id) as worker:
            return _run_worker_polls(
                runtime, session_id, worker, venue, source, provider,
                max_weight, ticks, interval_seconds, max_consecutive_failures, sleeper, emit,
                OperationalError,
            )
    except (LeaseLost, OperationalError, ControlPathUnavailable):
        emit(json.dumps(_problem(0, "WorkerUnavailable", "Paper worker ownership unavailable.")))
        return EXIT_UNHEALTHY
    except GuardError:
        emit(json.dumps(_problem(0, "PaperCycleError", "Paper worker setup rejected.")))
        return EXIT_CONFIG
    except Exception:
        emit(json.dumps(_problem(0, "UnexpectedSoftwareError", "Unexpected paper worker error.")))
        return EXIT_SOFTWARE


def _run_worker_polls(runtime, session_id, worker, venue, source, provider, max_weight, ticks,
                      interval_seconds, max_consecutive_failures, sleeper, emit, operational_error):
    owner = "paper-" + uuid4().hex
    failures = 0
    only_contention = True
    for tick in range(1, ticks + 1):
        worker.check()
        contention = False
        try:
            result = _tick(runtime, session_id, owner, venue, source, provider, max_weight, operational_error)
        except ControlPathUnavailable as error:
            # Bounded lock, statement or connection wait (#277): transient,
            # retried by the next tick. Nothing was confirmed by the failed step.
            problem = (error.error_class, _BOUNDED_WAIT_MESSAGES[error.reason])
            contention = isinstance(error, LockWaitTimeout)
        except operational_error:
            problem = ("OperationalError", "Database connection interrupted; next tick will claim a new lease.")
        except LeaseLost:
            problem = ("LeaseLost", "Paper session lease unavailable.")
        except InvalidObservation:
            problem = ("InvalidObservation", "Unsafe observation discarded without a decision.")
        except VenueUnavailable:
            problem = ("VenueUnavailable", "Paper venue temporarily unavailable.")
        except (ConnectionError, TimeoutError):
            problem = ("NetworkError", "A paper endpoint connection failed.")
        except (GuardError, VenueRejected):
            emit(json.dumps({**_problem(tick, "PaperCycleError", "Paper cycle rejected; check private setup."),
                             "fatal": True}))
            worker.failure_reason = "paper_cycle_fatal"
            return EXIT_CONFIG
        except Exception:
            emit(json.dumps({**_problem(tick, "UnexpectedSoftwareError", "Unexpected paper cycle software error."),
                             "fatal": True}))
            worker.failure_reason = "unexpected_software_error"
            return EXIT_SOFTWARE
        else:
            if result.error_class:
                problem = (result.error_class, "Paper venue or market data unavailable.")
            else:
                problem = None
                event = asdict(result)
                event.pop("error_class")
                # Observability must not affect dispatch, the retry budget, or
                # the restart brake. An unavailable read is not a healthy model.
                try:
                    event["model_stop_reason"] = runtime.model_stop_reason(session_id)
                    event["model_health_available"] = True
                except (ControlPathUnavailable, operational_error):
                    event["model_stop_reason"] = None
                    event["model_health_available"] = False
                emit(json.dumps({"tick": tick, "event": "tick_result", **event}))

        if problem:
            failures += 1
            # A lock held by an operator or another worker is contention, not a crash.
            only_contention &= problem[0] == "LeaseLost" or contention
            emit(json.dumps(_problem(tick, *problem, failures=failures)))
            if failures >= max_consecutive_failures:
                break
        else:
            failures = 0
            only_contention = True
        if tick < ticks:
            # At most 5 minutes extra delay; don't shorten a long normal interval.
            delay = max(interval_seconds, min(300, interval_seconds * (2 ** min(6, failures))))
            sleeper(delay)
    if failures:
        if only_contention:
            # Lost leases alone neither trip the brake nor forgive prior failures.
            worker.reset_on_clean_exit = False
        else:
            worker.failure_reason = "consecutive_tick_failures"
        return EXIT_UNHEALTHY
    return 0


def make_poll_runtime(dsn: str) -> PaperRuntime:
    """Bound database connection establishment and classify invalid DSNs."""
    from psycopg import ProgrammingError
    from psycopg.conninfo import conninfo_to_dict, make_conninfo

    try:
        settings = conninfo_to_dict(dsn)
        timeout = int(settings.pop("connect_timeout", "5"))
        if not 1 <= timeout <= 30:
            raise ValueError
        normalized_dsn = make_conninfo(connect_timeout=timeout, **settings)
    except (ProgrammingError, ValueError):
        raise GuardError("invalid PostgreSQL polling connection configuration") from None
    return PaperRuntime(normalized_dsn)


def _build_clients(model_path: Path, account: str):
    try:
        values = load_json(model_path.read_text(encoding="utf-8"))
        if not isinstance(values, dict) or type(values.get("provider")) is not str:
            raise ValueError
        signature(ModelConfig).bind(**values)
        model_key = os.environ["QBT_MODEL_KEY"]
        paper_key = os.environ["QBT_ALPACA_PAPER_KEY"]
        paper_secret = os.environ["QBT_ALPACA_PAPER_SECRET"]
    except (OSError, KeyError, TypeError, ValueError):
        raise GuardError("invalid paper client configuration") from None
    try:
        model = ModelConfig(**values)
        gateway = ModelGateway(model, model_key)
        venue = AlpacaPaper(paper_key, paper_secret, expected_account_id=account)
        source = AlpacaMarketData(key_id=os.environ.get("QBT_ALPACA_DATA_KEY"),
                                  secret=os.environ.get("QBT_ALPACA_DATA_SECRET"))
    except ValueError:
        raise GuardError("invalid paper client configuration") from None
    return venue, source, gateway


def _parse_max_weight(text: str) -> Decimal:
    try:
        return Decimal(text)
    except InvalidOperation:
        raise argparse.ArgumentTypeError("max weight must be numeric") from None


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--session", required=True, help="existing dedicated paper runtime session")
    parser.add_argument("--model-config", type=Path, required=True, help="nonsecret ModelConfig JSON")
    parser.add_argument("--max-weight", type=_parse_max_weight, required=True)
    parser.add_argument("--ticks", type=int, default=1, help="bounded run; one paper poll by default")
    parser.add_argument("--interval-seconds", type=int, default=60, help="delay between polls, 30 to 3600 seconds")
    parser.add_argument("--max-consecutive-failures", type=int, default=5,
                        help="stop with exit 3 after this many transient failures (1–20)")
    parser.add_argument("--confirm-paper-only", action="store_true", required=True)
    args = parser.parse_args()
    try:
        from psycopg import OperationalError
    except ImportError:
        parser.exit(EXIT_CONFIG, "Paper polling requires the PostgreSQL driver.\n")
    if (
        not args.max_weight.is_finite() or not 0 <= args.max_weight <= 1
        or not 1 <= args.ticks <= 20_160 or not 30 <= args.interval_seconds <= 3600
        or not 1 <= args.max_consecutive_failures <= 20
    ):
        parser.exit(EXIT_CONFIG, "Invalid paper polling options.\n")
    dsn = os.environ.get("QBT_AGENTS_DSN")
    if not dsn:
        parser.exit(EXIT_CONFIG, "Paper polling requires a PostgreSQL connection configuration.\n")
    try:
        runtime = make_poll_runtime(dsn)
        session = runtime.status(args.session)
        if not {"consecutive_failures", "worker_active"} <= session.keys():
            # Upgrade an existing dedicated database before opening any provider clients.
            runtime.initialize()
        config = session["config"]
        account = config.get("paper_account_id")
        if not account:
            raise GuardError
        venue, source, gateway = _build_clients(args.model_config, account)
    except (OperationalError, ControlPathUnavailable):
        parser.exit(EXIT_UNHEALTHY, "Unable to read the paper session from PostgreSQL.\n")
    except GuardError:
        parser.exit(
            EXIT_CONFIG, "Paper cycle not completed. Check private configuration, credentials or runtime state.\n",
        )
    except Exception:
        parser.exit(EXIT_SOFTWARE, "Unexpected paper setup software error.\n")
    exit_code = run_polls(
        runtime, args.session, venue, source, gateway, max_weight=args.max_weight, ticks=args.ticks,
        interval_seconds=args.interval_seconds, max_consecutive_failures=args.max_consecutive_failures,
        emit=lambda line: print(line, flush=True),
    )
    if exit_code:
        parser.exit(exit_code)


if __name__ == "__main__":
    main()
