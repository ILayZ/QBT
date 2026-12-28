"""Transactional, single-instrument paper order orchestration.

The venue does not share a transaction with Postgres. A durable dispatch marker
means "may have been submitted", even if a crash happened before sending it.
"""

import logging
import re
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, Inexact, localcontext
from enum import StrEnum
from functools import wraps
from hashlib import sha256
from pathlib import Path
from typing import Any, Literal

from .model_gateway import MAX_RECEIPT_NANO_USD, MAX_RECEIPT_TOKENS, Failure, Receipt
from .venue_contract import (
    OrderIntent,
    PaperVenue,
    VenueAccountMismatch,
    VenueError,
    VenueOrder,
    VenueOrderReportUnusable,
    VenuePreflightFailed,
    VenueRejected,
    VenueSubmissionExpired,
)

_LOG = logging.getLogger(__name__)

OPEN = ("queued", "uncertain", "open")
TERMINAL = ("filled", "canceled", "rejected")
# Restart-then-pause brake (#218-B1): after this many consecutive abnormal
# worker exits the session is paused with reason "repeated_failures" and an
# explicit operator resume is required. The count is durable in Postgres so
# a process supervisor that restarts the worker cannot reset it.
MAX_RESTART_FAILURES = 5
_OPERATOR_LOCK_TIMEOUT = "10s"
_OPERATOR_STATEMENT_TIMEOUT = "15s"
# Control paths (#277): status reads, claim, reconciliation, balance checks
# and cancellation reuse the operator pause/resume bounds. A wait that runs
# out raises a classified, retryable ControlPathUnavailable instead of
# blocking a poll or an operator indefinitely. Dispatch, queueing and model
# reservations keep their existing transactions.
_CONTROL_LOCK_TIMEOUT = "10s"
_CONTROL_STATEMENT_TIMEOUT = "15s"
# Applied only when the DSN does not set its own connect_timeout.
_CONTROL_CONNECT_TIMEOUT = 5
# Largest page of operator order history returned by one status call.
MAX_HISTORY_PAGE = 1000
SAFE_ID = re.compile(r"[A-Za-z0-9._:/-]{1,128}")
ZERO = Decimal(0)
MAX_DECIMAL = Decimal("999999999999999999")
SCALE = -12
_HARD_QUARANTINES = {"venue_mismatch", "dispatch_evidence_mismatch"}


class ModelStopReason(StrEnum):
    """Sanitized evidence of why persistent model calls cannot continue."""

    OVERAGE = "overage"
    TIMEOUT_USAGE_UNKNOWN = "timeout_usage_unknown"
    UNRESOLVED_PRIOR_EPOCH = "unresolved_prior_epoch"
    BUDGET_EXHAUSTED = "budget_exhausted"


_MODEL_PREFLIGHT_FAILURES = {
    Failure.INVALID_OBSERVATION, Failure.REQUEST_TOO_LARGE, Failure.BUDGET_EXHAUSTED, Failure.BUSY,
}
# Literal so the planner can prove the agents_order_active partial index applies.
_ACTIVE_STATES_SQL = "('queued','uncertain','open')"

# Use the same durable journal point for displayed ages and TTL enforcement.
# Missing evidence leaves the age unknown; a market bar timestamp is not an
# order timestamp and cannot safely stand in for one.
_ORDER_AGE_JOIN = """
LEFT JOIN LATERAL (
    SELECT kind, recorded_at FROM agents_journal WHERE session_id=o.session_id
    AND kind IN ('queued','dispatch_marked')
    AND kind=CASE WHEN o.state='queued' THEN 'queued' ELSE 'dispatch_marked' END
    AND payload->>'client_order_id'=o.client_id
    ORDER BY seq DESC LIMIT 1
) j ON true
"""


# A started automatic cancel is spent even after process death. The fenced
# second transaction may record a skip only while certain it did not send.
# Recheck this condition while holding the session lock before marking again.
_TTL_ATTEMPT_AVAILABLE = """
(SELECT kind FROM agents_journal WHERE session_id=o.session_id
 AND kind IN ('ttl_cancel','ttl_cancel_skipped')
 AND payload->>'client_order_id'=o.client_id
 ORDER BY seq DESC LIMIT 1) IS DISTINCT FROM 'ttl_cancel'
"""


# One order row as status reports it. Cancellation fields come from terminal
# evidence only (agents_journal_cancel_evidence index); missing evidence is null.
_ORDER_SELECT = (
    "SELECT o.client_id,o.state,o.side,o.quantity,o.limit_price,o.filled,o.venue_id,o.reconcile_needed,"
    "c.recorded_at AS canceled_at,c.reason AS cancel_reason FROM agents_order o "
    "LEFT JOIN LATERAL (SELECT j.recorded_at,coalesce(j.payload->>'reason','venue_reported') AS reason "
    "FROM agents_journal j WHERE j.session_id=o.session_id AND j.payload->>'client_order_id'=o.client_id "
    "AND (j.kind IN ('unsent_canceled','dispatch_unmarked') "
    "OR (j.kind='venue_update' AND j.payload->>'state'='canceled')) "
    "ORDER BY j.seq DESC LIMIT 1) c ON o.state='canceled' "
)
# Only explicit never-authorized resolutions are watched. The range is over
# the journal timestamp, not observed_at; old canceled orders are not scanned.
_RESOLVED_WATCH_SQL = """
SELECT o.* FROM agents_journal AS r
JOIN agents_order AS o ON o.session_id=r.session_id AND o.client_id=r.payload->>'client_order_id'
LEFT JOIN LATERAL (
    SELECT w.recorded_at FROM agents_journal AS w
    WHERE w.session_id=r.session_id AND w.payload->>'client_order_id'=o.client_id
    AND w.kind='resolved_unsent_watch' ORDER BY w.recorded_at DESC LIMIT 1
) AS recent ON true
WHERE r.session_id=%(sid)s AND r.kind='dispatch_unmarked' AND r.payload->>'reason'='never_authorized'
AND r.recorded_at > %(now)s - interval '24 hours' AND r.recorded_at <= %(now)s
AND o.state='canceled' AND o.dispatch_stage='prepared' AND NOT o.reconcile_needed
AND o.filled=0 AND o.notional=0 AND o.venue_id IS NULL
AND (recent.recorded_at IS NULL OR recent.recorded_at <= %(now)s - interval '15 minutes')
ORDER BY recent.recorded_at NULLS FIRST, r.recorded_at, r.seq LIMIT 1
"""

# Polling reads only active orders; this never scans terminal history.
_ACTIVE_ORDERS_SQL = (
    _ORDER_SELECT + "WHERE o.session_id=%s AND o.state IN " + _ACTIVE_STATES_SQL + " ORDER BY o.client_id"
)
_OLDEST_ACTIVE_SQL = (
    "SELECT o.client_id,o.state,j.kind AS age_since,"
    "extract(epoch FROM (%s-j.recorded_at)) AS age_seconds "
    "FROM agents_order o " + _ORDER_AGE_JOIN +
    "WHERE o.session_id=%s AND o.state IN " + _ACTIVE_STATES_SQL +
    " ORDER BY age_seconds DESC NULLS LAST,o.client_id LIMIT 1"
)
_HISTORY_SQL = _ORDER_SELECT + "WHERE o.session_id=%s ORDER BY o.client_id"
_HISTORY_PAGE_SQL = _ORDER_SELECT + "WHERE o.session_id=%s AND o.client_id>%s ORDER BY o.client_id LIMIT %s"
_ORDER_SQL = _ORDER_SELECT + "WHERE o.session_id=%s AND o.client_id=%s"
# Reservation checks in queue(): literal states so agents_order_active serves them.
_ACTIVE_EXISTS_SQL = "SELECT 1 FROM agents_order WHERE session_id=%s AND state IN " + _ACTIVE_STATES_SQL + " LIMIT 1"
_RESERVATIONS_SQL = (
    "SELECT coalesce(sum((quantity-filled)*limit_price) FILTER (WHERE side='buy'),0) AS buy, "
    "coalesce(sum(quantity-filled) FILTER (WHERE side='sell'),0) AS sell "
    "FROM agents_order WHERE session_id=%s AND state IN " + _ACTIVE_STATES_SQL
)


@dataclass(frozen=True)
class CancelResult:
    state: str
    outcome: Literal["canceled", "already_terminal", "terminal_during_cancel", "unconfirmed"]

    @property
    def canceled(self) -> bool:
        return self.state == "canceled" and self.confirmed

    @property
    def confirmed(self) -> bool:
        return self.outcome != "unconfirmed"


class GuardError(RuntimeError):
    """The operation was declined without contacting the venue."""


class LeaseLost(GuardError):
    """A worker no longer owns the session."""


class ControlPathUnavailable(RuntimeError):
    """A bounded control-path database wait failed; retry later.

    The failing transaction rolled back, so it confirmed nothing. Steps that
    an operation committed earlier (for example a durable cancel marker)
    still stand and are resolved by ordinary reconciliation. This is not a
    GuardError: the request was not declined, the database was unavailable.
    """

    retryable = True
    reason = "database_unavailable"
    error_class = "DatabaseUnavailable"


class LockWaitTimeout(ControlPathUnavailable):
    """Another transaction held the session or order lock past lock_timeout."""

    reason = "lock_timeout"
    error_class = "DatabaseLockTimeout"


class StatementWaitTimeout(ControlPathUnavailable):
    """A statement ran or waited past statement_timeout."""

    reason = "statement_timeout"
    error_class = "DatabaseStatementTimeout"


class DatabaseUnavailable(ControlPathUnavailable):
    """The connection could not be opened or was lost mid-transaction."""

    reason = "connection_failed"
    error_class = "DatabaseUnavailable"


def classify_database_error(error: BaseException) -> ControlPathUnavailable | None:
    """Map a psycopg wait or connection failure to a retryable class, else None."""
    if isinstance(error, ControlPathUnavailable):
        return error
    try:
        from psycopg import OperationalError, errors
    except ImportError:
        return None
    if isinstance(error, errors.LockNotAvailable):
        return LockWaitTimeout("database lock wait timed out")
    if isinstance(error, errors.QueryCanceled):
        return StatementWaitTimeout("database statement timed out")
    if isinstance(error, OperationalError):
        state = getattr(error, "sqlstate", None)
        if state is None or state.startswith("08") or state in ("57P01", "57P02", "57P03"):
            return DatabaseUnavailable("database connection failed")
    return None


def _identifier(value: object) -> str:
    if not isinstance(value, str) or not SAFE_ID.fullmatch(value):
        raise GuardError("invalid identifier")
    return value


def _amount(value: object, *, positive: bool = False) -> Decimal:
    if (
        not isinstance(value, Decimal)
        or not value.is_finite()
        or not ZERO <= value <= MAX_DECIMAL
        or value.as_tuple().exponent < SCALE
        or (positive and value == ZERO)
    ):
        raise GuardError("invalid fixed-precision amount")
    return value


def _exact(function):
    @wraps(function)
    def wrapped(*args, **kwargs):
        with localcontext() as context:
            context.prec = 96
            context.traps[Inexact] = True
            return function(*args, **kwargs)

    return wrapped


def _ttl(seconds: int) -> int:
    if type(seconds) is not int or not 1 <= seconds <= 300:
        raise GuardError("lease TTL must be 1..300 seconds")
    return seconds


@dataclass(frozen=True)
class SessionConfig:
    symbol: str
    cash: Decimal
    max_order_notional: Decimal
    max_observation_age_seconds: int = 120
    paper_account_id: str | None = None
    max_open_order_age_seconds: int | None = None

    def snapshot(self) -> dict:
        if (
            type(self.max_observation_age_seconds) is not int
            or not 1 <= self.max_observation_age_seconds <= 86400
        ):
            raise GuardError("invalid observation age limit")
        config = {
            "symbol": _identifier(self.symbol),
            "initial_cash": str(_amount(self.cash)),
            "max_order_notional": str(_amount(self.max_order_notional, positive=True)),
            "max_observation_age_seconds": self.max_observation_age_seconds,
        }
        if self.paper_account_id is not None:
            config["paper_account_id"] = _identifier(self.paper_account_id)
        age = self.max_open_order_age_seconds
        if age is not None:
            if type(age) is not int or not 1 <= age <= 604800:
                raise GuardError("open order age limit must be 1..604800 seconds")
            config["max_open_order_age_seconds"] = age
        return config


@dataclass(frozen=True)
class Observation:
    id: str
    observed_at: datetime
    data: dict


@dataclass(frozen=True)
class Lease:
    session_id: str
    owner: str
    epoch: int


def restart_braked(session: dict) -> bool:
    return session["paused"] and session["consecutive_failures"] >= MAX_RESTART_FAILURES


class _WorkerRun:
    def __init__(self, db):
        self._db = db
        self.failure_reason: str | None = None
        self.reset_on_clean_exit = True

    def check(self) -> None:
        # Probe the same connection that owns the worker lock before a tick.
        with self._db.transaction():
            self._db.execute("SELECT 1")

class PaperRuntime:
    """Store operator state and drive one paper session using a fenced lease."""

    def __init__(self, dsn: str):
        self._dsn = dsn

    @contextmanager
    def _transaction(self):
        # Offline fixture runs and their tests do not need a PostgreSQL driver.
        import psycopg
        from psycopg.rows import dict_row

        with psycopg.connect(self._dsn, row_factory=dict_row) as conn:
            yield conn

    @contextmanager
    def _bounded(self, *, snapshot: bool = False, lock_timeout: str | None = None,
                 statement_timeout: str | None = None):
        """One transaction whose connect, lock and statement waits are bounded.

        A failed wait is re-raised as a classified ControlPathUnavailable.
        ``snapshot`` makes it a read-only REPEATABLE READ transaction: every
        query sees one consistent committed state without taking row locks,
        so a status read never queues behind dispatch or an operator.
        """
        import psycopg
        from psycopg import IsolationLevel
        from psycopg.conninfo import conninfo_to_dict
        from psycopg.rows import dict_row

        extra = {}
        try:
            if "connect_timeout" not in conninfo_to_dict(self._dsn):
                extra["connect_timeout"] = _CONTROL_CONNECT_TIMEOUT
        except psycopg.ProgrammingError:
            pass  # Let connect report an invalid DSN exactly as before.
        try:
            with psycopg.connect(self._dsn, row_factory=dict_row, **extra) as conn:
                if snapshot:
                    conn.isolation_level = IsolationLevel.REPEATABLE_READ
                    conn.read_only = True
                conn.execute(
                    "SELECT set_config('lock_timeout', %s, true), set_config('statement_timeout', %s, true)",
                    (lock_timeout or _CONTROL_LOCK_TIMEOUT, statement_timeout or _CONTROL_STATEMENT_TIMEOUT),
                )
                yield conn
        except psycopg.OperationalError as error:
            classified = classify_database_error(error)
            if classified is None:
                raise
            raise classified from error

    def initialize(self) -> None:
        with self._transaction() as db:
            db.execute(Path(__file__).with_suffix(".sql").read_text())

    @staticmethod
    def _audit(db, sid: str, kind: str, **payload: Any) -> None:
        from psycopg.types.json import Jsonb

        db.execute(
            "INSERT INTO agents_journal (session_id, kind, payload) VALUES (%s, %s, %s)",
            (sid, kind, Jsonb({"version": 1, **payload})),
        )

    @staticmethod
    def _session(db, sid: str):
        row = db.execute(
            "SELECT *, clock_timestamp() AS db_now FROM agents_session "
            "WHERE session_id = %s FOR UPDATE",
            (sid,),
        ).fetchone()
        if row is None:
            raise GuardError("unknown session")
        return row

    def create_session(self, session_id: str, config: SessionConfig) -> None:
        from psycopg.types.json import Jsonb

        sid, snapshot = _identifier(session_id), config.snapshot()
        with self._transaction() as db:
            added = db.execute(
                "INSERT INTO agents_session (session_id,schema_version,config,cash,position) "
                "VALUES (%s,1,%s,%s,0) ON CONFLICT DO NOTHING RETURNING session_id",
                (sid, Jsonb(snapshot), config.cash),
            ).fetchone()
            if added:
                self._audit(db, sid, "session_created", config=snapshot)
            else:
                existing = db.execute(
                    "SELECT config FROM agents_session WHERE session_id=%s", (sid,)
                ).fetchone()
                if not existing:
                    raise GuardError("dedicated paper account already belongs to another session")
                if existing["config"] != snapshot:
                    raise GuardError("session config is immutable")

    def claim(self, session_id: str, owner: str, ttl_seconds: int = 30) -> Lease:
        sid, owner = _identifier(session_id), _identifier(owner)
        ttl = _ttl(ttl_seconds)
        with self._bounded() as db:
            self._session(db, sid)
            r = db.execute(
                "UPDATE agents_session SET lease_owner=%s, lease_epoch=lease_epoch+1, "
                "lease_until=clock_timestamp()+make_interval(secs => %s) "
                "WHERE session_id=%s AND (lease_until IS NULL OR lease_until<=clock_timestamp()) "
                "RETURNING lease_epoch",
                (owner, ttl, sid),
            ).fetchone()
            if r is None:
                raise LeaseLost("session already leased")
            return Lease(sid, owner, r["lease_epoch"])

    def _fence(self, db, lease: Lease):
        r = self._session(db, lease.session_id)
        now = db.execute("SELECT clock_timestamp() AS now").fetchone()["now"]
        if (
            r["lease_owner"] != lease.owner
            or r["lease_epoch"] != lease.epoch
            or r["lease_until"] is None
            or r["lease_until"] <= now
        ):
            raise LeaseLost("lease expired or fenced out")
        return {**r, "db_now": now}

    def heartbeat(self, lease: Lease, ttl_seconds: int = 30) -> None:
        ttl = _ttl(ttl_seconds)
        with self._transaction() as db:
            self._fence(db, lease)
            db.execute(
                "UPDATE agents_session SET lease_until=clock_timestamp()+make_interval(secs => %s) "
                "WHERE session_id=%s",
                (ttl, lease.session_id),
            )

    def release(self, lease: Lease) -> None:
        with self._transaction() as db:
            self._fence(db, lease)
            db.execute(
                "UPDATE agents_session SET lease_owner=NULL, lease_until=NULL WHERE session_id=%s",
                (lease.session_id,),
            )

    def _record_worker_failure(self, db, sid: str, reason: str) -> None:
        row = self._session(db, sid)
        failures = min(int(row["consecutive_failures"]) + 1, MAX_RESTART_FAILURES)
        db.execute(
            "UPDATE agents_session SET consecutive_failures=%s WHERE session_id=%s",
            (failures, sid),
        )
        self._audit(db, sid, "worker_failure", reason=reason, consecutive_failures=failures)
        if failures == MAX_RESTART_FAILURES and not row["paused"]:
            self._pause(db, sid, "repeated_failures")

    @contextmanager
    def worker_run(self, session_id: str):
        """Own one worker run, including idle intervals between execution leases.

        The dedicated connection owns a session-level advisory lock. No SQL
        transaction is held during ticks or sleep. The normal execution lease
        still fences every order operation.
        """
        sid = _identifier(session_id)
        with self._transaction() as db:
            acquired = db.execute(
                "SELECT pg_try_advisory_lock(hashtextextended(%s, 0)) AS acquired",
                ("qbt-agents-worker:" + sid,),
            ).fetchone()["acquired"]
            if not acquired:
                raise LeaseLost("paper worker already running")
            if self._session(db, sid)["worker_active"]:
                self._record_worker_failure(db, sid, "unclean_restart")
            db.execute("UPDATE agents_session SET worker_active=true WHERE session_id=%s", (sid,))
            db.commit()
            worker = _WorkerRun(db)
            try:
                yield worker
            except BaseException as error:
                clean = isinstance(error, KeyboardInterrupt) or (
                    isinstance(error, SystemExit) and error.code in (None, 0)
                )
                reason = None if clean else "worker_error"
                try:
                    self._finish_worker(db, sid, reason, reset=clean and worker.reset_on_clean_exit)
                except Exception:
                    # Preserve the original exception. A failed exit commit
                    # leaves the marker for the next owner to count.
                    pass
                raise
            else:
                self._finish_worker(
                    db, sid, worker.failure_reason,
                    reset=worker.failure_reason is None and worker.reset_on_clean_exit,
                )

    def _finish_worker(self, db, sid: str, reason: str | None, *, reset: bool) -> None:
        with db.transaction():
            if reason is not None:
                self._record_worker_failure(db, sid, reason)
            # Never forgive a crash streak mid-run, or erase evidence while paused.
            db.execute(
                "UPDATE agents_session SET worker_active=false, consecutive_failures="
                "CASE WHEN %s AND NOT paused THEN 0 ELSE consecutive_failures END WHERE session_id=%s",
                (reset, sid),
            )

    @staticmethod
    def _session_snapshot(db, sid: str):
        # No FOR UPDATE: the REPEATABLE READ snapshot already gives one
        # consistent view of the session and its orders without waiting for
        # an in-flight dispatch or operator transaction to release the row.
        row = db.execute(
            "SELECT *, clock_timestamp() AS db_now FROM agents_session WHERE session_id = %s", (sid,),
        ).fetchone()
        if row is None:
            raise GuardError("unknown session")
        return row

    def status(self, session_id: str, *, limit: int | None = None, after: str | None = None) -> dict:
        """Session state, its order history ordered by client ID and the oldest active order.

        Without ``limit`` every order is returned, as before. With ``limit``
        (1..MAX_HISTORY_PAGE) at most that many orders after client ID
        ``after`` are returned, plus ``next_after``: the cursor for the next
        page, or None on the last one. Reads one snapshot and takes no lock.
        """
        sid = _identifier(session_id)
        if limit is not None and (type(limit) is not int or not 1 <= limit <= MAX_HISTORY_PAGE):
            raise GuardError(f"history page size must be 1..{MAX_HISTORY_PAGE}")
        cursor = _identifier(after) if after is not None else None
        if cursor is not None and limit is None:
            raise GuardError("a history cursor requires a page size")
        with self._bounded(snapshot=True) as db:
            session = self._session_snapshot(db, sid)
            if limit is None:
                orders = db.execute(_HISTORY_SQL, (sid,)).fetchall()
                page = {}
            else:
                # One extra row proves another page exists, so an exactly
                # full last page still reports next_after=None.
                orders = db.execute(_HISTORY_PAGE_SQL, (sid, cursor or "", limit + 1)).fetchall()
                more = len(orders) > limit
                orders = orders[:limit]
                page = {"next_after": orders[-1]["client_id"] if more else None}
            active = db.execute(_OLDEST_ACTIVE_SQL, (session["db_now"], sid)).fetchone()
            return {**session, "orders": orders, "oldest_active_order": active, **page,
                    "model_stop_reason": self._reported_model_stop(db, sid, session["lease_epoch"])}

    def active_status(self, session_id: str) -> dict:
        """Session state and only its active (queued, uncertain, open) orders.

        The polling loop uses this instead of status(): its cost does not
        grow with terminal order history. ``active_orders`` has the same row
        shape as status()["orders"]. Reads one snapshot and takes no lock.
        """
        sid = _identifier(session_id)
        with self._bounded(snapshot=True) as db:
            session = self._session_snapshot(db, sid)
            orders = db.execute(_ACTIVE_ORDERS_SQL, (sid,)).fetchall()
            active = db.execute(_OLDEST_ACTIVE_SQL, (session["db_now"], sid)).fetchone()
            return {**session, "active_orders": orders, "oldest_active_order": active}

    def order(self, session_id: str, client_id: str) -> dict | None:
        """One order in the status row shape, or None. Takes no lock."""
        return self.order_status(session_id, client_id)["order"]

    def order_status(self, session_id: str, client_id: str) -> dict:
        """Session state plus one order (``order``, or None) from one snapshot.

        Lets a caller judge an order and the session's pause state from the
        same consistent view, as status() did. Takes no lock.
        """
        sid, cid = _identifier(session_id), _identifier(client_id)
        with self._bounded(snapshot=True) as db:
            session = self._session_snapshot(db, sid)
            return {**session, "order": db.execute(_ORDER_SQL, (sid, cid)).fetchone()}

    def journal(self, session_id: str, *, through_seq: int | None = None) -> list[dict]:
        """Journal events in sequence order, optionally only up to ``through_seq``.

        Bounded like status(): one read-only snapshot, no row lock, and a
        classified ControlPathUnavailable if a wait runs out.
        """
        if through_seq is not None and type(through_seq) is not int:
            raise GuardError("journal sequence must be an integer")
        with self._bounded(snapshot=True) as db:
            return db.execute(
                "SELECT seq,recorded_at,kind,payload FROM agents_journal WHERE session_id=%s "
                "AND (%s::bigint IS NULL OR seq<=%s) ORDER BY seq",
                (_identifier(session_id), through_seq, through_seq),
            ).fetchall()

    def _pause(self, db, sid: str, reason: str) -> None:
        changed = db.execute(
            "UPDATE agents_session SET paused=true,pause_reason=%s WHERE session_id=%s "
            "AND (NOT paused OR pause_reason IS DISTINCT FROM %s) RETURNING session_id",
            (reason, sid, reason),
        ).fetchone()
        if changed:
            self._audit(db, sid, "paused", reason=reason)

    def _quarantine_account(self, db, session) -> None:
        if session["pause_reason"] not in _HARD_QUARANTINES:
            self._pause(db, session["session_id"], "venue_mismatch")
            self._audit(db, session["session_id"], "venue_account_mismatch")

    def quarantine_account_mismatch(self, lease: Lease) -> None:
        """Durably fence a positively mismatched paper account observed by the poller."""
        with self._bounded() as db:
            session = self._fence(db, lease)
            self._quarantine_account(db, session)

    def _set_paused(self, db, session, sid: str, paused: bool) -> None:
        if type(paused) is not bool:
            raise GuardError("paused must be boolean")
        if paused:
            # A manual pause must not clear an outstanding venue mismatch.
            if not session["paused"]:
                self._pause(db, sid, "operator")
            return
        if self._uncertain(db, sid) or session["pause_reason"] in _HARD_QUARANTINES | {"balance_mismatch"}:
            raise GuardError("reconcile uncertainty before unpausing")
        db.execute(
            "UPDATE agents_session SET paused=false,pause_reason=NULL,"
            "consecutive_failures=CASE WHEN paused THEN 0 ELSE consecutive_failures END WHERE session_id=%s",
            (sid,),
        )
        self._audit(db, sid, "resumed", previous_reason=session["pause_reason"])

    def set_paused(self, session_id: str, paused: bool) -> None:
        sid = _identifier(session_id)
        with self._transaction() as db:
            self._set_paused(db, self._session(db, sid), sid, paused)

    def operator_set_paused(self, session_id: str, paused: bool, *, operator: str) -> None:
        """Serialize emergency controls with dispatch without requiring the worker lease."""
        sid, actor = _identifier(session_id), _identifier(operator)
        with self._bounded(lock_timeout=_OPERATOR_LOCK_TIMEOUT, statement_timeout=_OPERATOR_STATEMENT_TIMEOUT) as db:
            session = self._session(db, sid)
            self._set_paused(db, session, sid, paused)
            self._audit(db, sid, "operator_action", action="pause" if paused else "resume", operator=actor)

    @staticmethod
    def _uncertain(db, sid: str) -> bool:
        return bool(
            db.execute(
                "SELECT 1 FROM agents_order WHERE session_id=%s "
                "AND (state='uncertain' OR reconcile_needed) LIMIT 1", (sid,)
            ).fetchone()
        )

    @staticmethod
    def _fresh(session, observed_at: datetime) -> bool:
        age = (session["db_now"].astimezone(timezone.utc) - observed_at.astimezone(timezone.utc)).total_seconds()
        return 0 <= age <= session["config"]["max_observation_age_seconds"]

    @staticmethod
    def _observation_deadline(session, observed_at: datetime) -> datetime:
        try:
            return observed_at.astimezone(timezone.utc) + timedelta(
                seconds=session["config"]["max_observation_age_seconds"],
            )
        except OverflowError:
            raise GuardError("invalid observation deadline") from None

    @staticmethod
    def _find(db, sid: str, client_id: str):
        return db.execute(
            "SELECT * FROM agents_order WHERE session_id=%s AND client_id=%s",
            (sid, client_id),
        ).fetchone()

    def _order(self, session, row) -> OrderIntent:
        return OrderIntent(
            client_order_id=row["client_id"],
            symbol=session["config"]["symbol"],
            side=row["side"],
            quantity=row["quantity"],
            limit_price=row["limit_price"],
            submission_deadline=row["submission_deadline"] or self._observation_deadline(session, row["observed_at"]),
        )

    def record_decision(
        self, lease: Lease, observation: Observation, intent: dict, outcome: str, reason: str,
    ) -> None:
        """Journal an idempotent HOLD/rejection without creating an order."""
        oid, sid = _identifier(observation.id), lease.session_id
        if (
            outcome not in ("hold", "reject")
            or not isinstance(observation.observed_at, datetime)
            or observation.observed_at.utcoffset() is None
            or not isinstance(observation.data, dict)
            or not isinstance(intent, dict)
        ):
            raise GuardError("invalid non-executable decision")
        _identifier(reason)
        payload = {
            "observation_id": oid, "observed_at": observation.observed_at.isoformat(),
            "observation": observation.data, "intent": intent, "risk": outcome, "reason": reason,
        }
        with self._transaction() as db:
            session = self._fence(db, lease)
            previous = self._decision(db, sid, oid)
            if previous:
                if previous["kind"] == "decision" and previous["payload"] == {"version": 1, **payload}:
                    return
                raise GuardError("observation identifier already has a different decision")
            self._audit(db, sid, "decision", **payload)
            if reason == "model_usage_exceeded" and not session["paused"]:
                # Commit the declined decision and durable circuit breaker
                # together. A replacement gateway must not silently retry.
                self._pause(db, sid, "model_usage_exceeded")

    @staticmethod
    def _decision(db, sid: str, oid: str):
        return db.execute(
            "SELECT kind,payload FROM agents_journal WHERE session_id=%s "
            "AND kind IN ('decision','queued') AND payload->>'observation_id'=%s",
            (sid, oid),
        ).fetchone()

    def reserve_model_call(
        self, lease: Lease, observation_id: str, config_sha256: str,
        amount_nano_usd: int, max_calls: int, max_nano_usd: int,
    ) -> bool:
        """Atomically reserve a bounded provider call before any network I/O."""
        return self.reserve_model_call_with_reason(
            lease, observation_id, config_sha256, amount_nano_usd, max_calls, max_nano_usd,
        ) is None

    def reserve_model_call_with_reason(
        self, lease: Lease, observation_id: str, config_sha256: str,
        amount_nano_usd: int, max_calls: int, max_nano_usd: int,
    ) -> ModelStopReason | Literal["not_eligible"] | None:
        """Reserve before sending; None confirms admission, otherwise return a fixed denial reason."""
        oid = _identifier(observation_id)
        if (
            not isinstance(config_sha256, str) or re.fullmatch(r"[a-f0-9]{64}", config_sha256) is None
            or any(type(x) is not int or not 1 <= x <= 10**15
                   for x in (amount_nano_usd, max_calls, max_nano_usd))
        ):
            raise GuardError("invalid pinned model budget")
        sid = lease.session_id
        with self._transaction() as db:
            session = self._fence(db, lease)
            if session["paused"] or self._uncertain(db, sid) or self._decision(db, sid, oid):
                return "not_eligible"
            stopped = self._model_latch(db, sid)
            if stopped is not None:
                return stopped
            if self._unresolved_prior_model_calls(db, sid, lease.epoch):
                return ModelStopReason.UNRESOLVED_PRIOR_EPOCH
            total = db.execute(
                "SELECT count(*) AS calls, coalesce(sum((payload->>'amount')::numeric),0) AS spent, "
                "bool_or(payload->>'config'<>%s) AS different, "
                "bool_or(payload->>'observation_id'=%s) AS already_reserved "
                "FROM agents_journal WHERE session_id=%s AND kind='model_reserved'",
                (config_sha256, oid, sid),
            ).fetchone()
            if total["different"] or total["already_reserved"]:
                return "not_eligible"
            if total["calls"] >= max_calls or total["spent"] + amount_nano_usd > max_nano_usd:
                return ModelStopReason.BUDGET_EXHAUSTED
            self._audit(db, sid, "model_reserved", observation_id=oid, config=config_sha256,
                        amount=amount_nano_usd, lease_epoch=lease.epoch)
            return None

    @staticmethod
    def _unresolved_prior_model_calls(db, sid: str, epoch: int) -> int:
        # Legacy reservations have no epoch and no trustworthy settlement.
        return db.execute(
            """
            SELECT count(*) AS unresolved
            FROM agents_journal AS r
            WHERE r.session_id=%s AND r.kind='model_reserved'
              AND r.payload->>'lease_epoch' IS DISTINCT FROM %s::text
              AND NOT EXISTS (
                  SELECT 1 FROM agents_journal AS s
                  WHERE s.session_id=r.session_id AND s.kind='model_receipt'
                    AND s.payload->>'observation_id'=r.payload->>'observation_id'
                    AND s.payload->>'status' IN ('reported', 'not_sent', 'overage')
              )
            """, (sid, epoch),
        ).fetchone()["unresolved"]

    def record_model_receipt(
        self, lease: Lease, observation_id: str, receipt: object,
    ) -> Literal["reported", "usage_unknown", "unmatched", "not_sent", "overage"]:
        """Settle a reserved observation once, without returning budget to the session."""
        oid, sid = _identifier(observation_id), lease.session_id
        with self._transaction() as db:
            session = self._fence(db, lease)
            reservation = db.execute(
                "SELECT payload FROM agents_journal WHERE session_id=%s AND kind='model_reserved' "
                "AND payload->>'observation_id'=%s", (sid, oid),
            ).fetchone()
            if not reservation or reservation["payload"].get("lease_epoch") != lease.epoch:
                raise GuardError("no model reservation for this observation and lease epoch")
            pinned = reservation["payload"]
            fields: dict[str, Any] = {"observation_id": oid, "config": pinned["config"], "status": "unmatched"}
            identity_matches = (
                isinstance(receipt, Receipt) and receipt.config_sha256 == pinned["config"]
                and type(receipt.reserved_nano_usd) is int
            )
            if (
                identity_matches and receipt.reserved_nano_usd == 0 and receipt.call_index is None
                and (receipt.input_tokens, receipt.output_tokens, receipt.estimated_nano_usd) == (None, None, None)
                and isinstance(receipt.failure, Failure) and receipt.failure in _MODEL_PREFLIGHT_FAILURES
            ):
                fields.update(status="not_sent", failure=receipt.failure.value)
            elif (
                identity_matches and receipt.reserved_nano_usd == pinned["amount"]
                and type(receipt.call_index) is int and receipt.call_index > 0
                and isinstance(receipt.request_sha256, str)
                and re.fullmatch(r"[a-f0-9]{64}", receipt.request_sha256)
                and (receipt.failure is None or isinstance(receipt.failure, Failure))
            ):
                tokens = (receipt.input_tokens, receipt.output_tokens)
                estimated = receipt.estimated_nano_usd
                known = (
                    all(type(n) is int and 0 <= n <= MAX_RECEIPT_TOKENS for n in tokens)
                    and type(estimated) is int and 0 <= estimated <= MAX_RECEIPT_NANO_USD
                )
                if known or (tokens == (None, None) and estimated is None):
                    overage = receipt.failure is Failure.USAGE_EXCEEDED or (known and estimated > pinned["amount"])
                    fields.update(
                        status="overage" if overage else "reported" if known else "usage_unknown",
                        request_sha256=receipt.request_sha256,
                        input_tokens=receipt.input_tokens, output_tokens=receipt.output_tokens,
                        estimated_nano_usd=estimated,
                        failure=receipt.failure.value if receipt.failure is not None else None,
                    )
            previous = db.execute(
                "SELECT payload FROM agents_journal WHERE session_id=%s AND kind='model_receipt' "
                "AND payload->>'observation_id'=%s", (sid, oid),
            ).fetchone()
            if previous:
                if previous["payload"] != {"version": 1, **fields}:
                    raise GuardError("model reservation already has a different receipt")
            else:
                self._audit(db, sid, "model_receipt", **fields)
                # Record the pause with the receipt, before a separate decision
                # transaction, and preserve a pre-existing operator/venue pause.
                if fields["status"] == "overage" and not session["paused"]:
                    self._pause(db, sid, "model_usage_exceeded")
            return fields["status"]

    @staticmethod
    def _model_latch(db, sid: str) -> ModelStopReason | None:
        row = db.execute(
            "SELECT payload->>'status' AS status FROM agents_journal "
            "WHERE session_id=%s AND kind='model_receipt' "
            "AND (payload->>'status'='overage' OR payload->>'failure'='timeout') "
            "ORDER BY (payload->>'status'='overage') DESC NULLS LAST LIMIT 1", (sid,),
        ).fetchone()
        if row is None:
            return None
        return (ModelStopReason.OVERAGE if row["status"] == "overage"
                else ModelStopReason.TIMEOUT_USAGE_UNKNOWN)

    def _reported_model_stop(
        self, db, sid: str, epoch: int, *, counts: dict | None = None,
    ) -> ModelStopReason | None:
        if counts is None:
            latch = self._model_latch(db, sid)
            if latch is not None:
                return latch
            unresolved = self._unresolved_prior_model_calls(db, sid, epoch)
        else:
            if counts["overages"]:
                return ModelStopReason.OVERAGE
            if counts["timeouts"]:
                return ModelStopReason.TIMEOUT_USAGE_UNKNOWN
            unresolved = counts["unresolved_prior_epoch"]
        if unresolved:
            return ModelStopReason.UNRESOLVED_PRIOR_EPOCH
        # The limits themselves are not persisted. Report a confirmed denial
        # until a subsequent reservation supersedes it, never infer from spend.
        exhausted = db.execute(
            """
            SELECT 1 FROM agents_journal
            WHERE session_id=%s AND kind='decision'
              AND payload->'intent'->>'model_stop_reason'='budget_exhausted'
              AND seq > coalesce((SELECT max(seq) FROM agents_journal
                                  WHERE session_id=%s AND kind='model_reserved'), 0)
            LIMIT 1
            """, (sid, sid),
        ).fetchone()
        return ModelStopReason.BUDGET_EXHAUSTED if exhausted else None

    def model_stop_reason(self, session_id: str) -> ModelStopReason | None:
        """Read model decision availability evidence without reading order history."""
        sid = _identifier(session_id)
        with self._bounded(snapshot=True) as db:
            session = self._session_snapshot(db, sid)
            return self._reported_model_stop(db, sid, session["lease_epoch"])

    def model_budget_status(self, session_id: str) -> dict:
        """Read one snapshot of reservations and sanitized receipt evidence."""
        sid = _identifier(session_id)
        with self._bounded(snapshot=True) as db:
            session = self._session_snapshot(db, sid)
            counts = db.execute(
                """
                SELECT count(*) FILTER (WHERE kind='model_reserved') AS reservations,
                       count(*) FILTER (WHERE kind='model_receipt') AS receipts,
                       count(*) FILTER (WHERE kind='model_receipt' AND payload->>'status'='usage_unknown')
                           AS usage_unknown,
                       count(*) FILTER (WHERE kind='model_receipt' AND payload->>'status'='unmatched')
                           AS unmatched_receipts,
                       count(*) FILTER (WHERE kind='model_receipt' AND payload->>'status'='not_sent') AS not_sent,
                       count(*) FILTER (WHERE kind='model_receipt' AND payload->>'status'='overage') AS overages,
                       count(*) FILTER (WHERE kind='model_receipt' AND payload->>'failure'='timeout') AS timeouts,
                       count(payload->>'estimated_nano_usd') FILTER (WHERE kind='model_receipt') AS priced_receipts,
                       coalesce(sum((payload->>'amount')::numeric)
                           FILTER (WHERE kind='model_reserved'),0) AS reserved_nano_usd,
                       sum((payload->>'estimated_nano_usd')::numeric)
                           FILTER (WHERE kind='model_receipt') AS estimated_nano_usd
                FROM agents_journal
                WHERE session_id=%s AND kind IN ('model_reserved', 'model_receipt')
                """, (sid,),
            ).fetchone()
            counts["unresolved_prior_epoch"] = self._unresolved_prior_model_calls(db, sid, session["lease_epoch"])
            counts["model_stop_reason"] = self._reported_model_stop(db, sid, session["lease_epoch"], counts=counts)
        counts["reservations_without_receipt"] = counts["reservations"] - counts["receipts"]
        for key in ("reserved_nano_usd", "estimated_nano_usd"):
            if counts[key] is not None:
                counts[key] = int(counts[key])
        return counts

    def model_recovery_evidence(self, session_id: str, *, limit: int = 100, after: int = 0) -> dict:
        """Read a bounded snapshot of anomalous reservations; never authorize recovery."""
        sid = _identifier(session_id)
        if type(limit) is not int or not 1 <= limit <= MAX_HISTORY_PAGE:
            raise GuardError(f"history page size must be 1..{MAX_HISTORY_PAGE}")
        if type(after) is not int or not 0 <= after <= (1 << 63) - 1:
            raise GuardError("invalid journal sequence cursor")
        with self._bounded(snapshot=True) as db:
            session = self._session_snapshot(db, sid)
            checkpoint = db.execute(
                "SELECT coalesce(max(seq), 0) AS through_seq FROM agents_journal WHERE session_id=%s", (sid,),
            ).fetchone()["through_seq"]
            # runtime.sql's agents_journal_model_receipt unique index permits
            # only one receipt per (session_id, observation_id), so the join
            # preserves the reservation sequence as a distinct page cursor.
            rows = db.execute(
                """
                SELECT r.seq, r.payload->>'observation_id' AS observation_id,
                       r.recorded_at AS reservation_recorded_at,
                       s.seq AS receipt_seq, s.recorded_at AS receipt_recorded_at,
                       r.payload->>'config' AS config_sha256,
                       (r.payload->>'amount')::bigint AS reserved_nano_usd,
                       (r.payload->>'lease_epoch')::bigint AS reservation_epoch,
                       s.payload->>'status' AS receipt_status,
                       (s.payload->>'estimated_nano_usd')::bigint AS estimated_nano_usd,
                       (s.payload->>'input_tokens')::bigint AS input_tokens,
                       (s.payload->>'output_tokens')::bigint AS output_tokens,
                       s.payload->>'request_sha256' AS request_sha256,
                       s.payload->>'failure' AS failure
                FROM agents_journal AS r
                LEFT JOIN agents_journal AS s
                  ON s.session_id=r.session_id AND s.kind='model_receipt'
                  AND s.payload->>'observation_id'=r.payload->>'observation_id'
                WHERE r.session_id=%s AND r.kind='model_reserved' AND r.seq>%s
                  AND (s.seq IS NULL OR s.payload->>'status' IN ('usage_unknown', 'unmatched', 'overage')
                       OR s.payload->>'failure'='timeout')
                ORDER BY r.seq LIMIT %s
                """, (sid, after, limit + 1),
            ).fetchall()
        entries = rows[:limit]
        for row in entries:
            for key in ("reservation_recorded_at", "receipt_recorded_at"):
                if row[key] is not None:
                    row[key] = row[key].astimezone(timezone.utc).isoformat()
            epoch = row["reservation_epoch"]
            row["epoch_relation"] = (
                "legacy" if epoch is None else "same" if epoch == session["lease_epoch"] else "different"
            )
        return {
            "session": sid, "lease_epoch": session["lease_epoch"], "paused": session["paused"],
            "journal_through_seq": checkpoint, "entries": entries,
            "next_after": entries[-1]["seq"] if len(rows) > limit else None,
        }

    def observation_seen(self, session_id: str, observation_id: str) -> bool:
        with self._bounded(snapshot=True) as db:
            return self._decision(db, _identifier(session_id), _identifier(observation_id)) is not None

    @_exact
    def queue(
        self,
        lease: Lease,
        observation: Observation,
        side: str,
        quantity: Decimal,
        limit_price: Decimal,
        intent: dict | None = None,
        *,
        quote_deadline: datetime | None = None,
    ) -> str:
        """Reserve assets and enqueue an already-sized limit order, atomically."""
        qty, limit = _amount(quantity, positive=True), _amount(limit_price, positive=True)
        oid, sid = _identifier(observation.id), lease.session_id
        if (
            side not in ("buy", "sell")
            or not isinstance(observation.observed_at, datetime)
            or observation.observed_at.utcoffset() is None
            or not isinstance(observation.data, dict)
            or (intent is not None and not isinstance(intent, dict))
        ):
            raise GuardError("invalid order or observation")
        cid = "qbt" + sha256(f"{sid}\0{oid}".encode()).hexdigest()[:29]
        if quote_deadline is not None:
            if not isinstance(quote_deadline, datetime) or quote_deadline.utcoffset() is None:
                raise GuardError("invalid quote deadline")
            quote_deadline = quote_deadline.astimezone(timezone.utc)
            if quote_deadline < observation.observed_at:
                raise GuardError("invalid quote deadline")
        with self._transaction() as db:
            session = self._fence(db, lease)
            deadline = (min(quote_deadline, self._observation_deadline(session, observation.observed_at))
                        if quote_deadline is not None else None)
            existing = self._find(db, sid, cid)
            if existing is not None:
                old = db.execute(
                    "SELECT payload FROM agents_journal "
                    "WHERE session_id=%s AND kind='queued' AND payload->>'client_order_id'=%s",
                    (sid, cid),
                ).fetchone()["payload"]
                if (
                    (existing["side"], existing["quantity"], existing["limit_price"], existing["observed_at"])
                    != (side, qty, limit, observation.observed_at)
                    or existing["submission_deadline"] != deadline
                    or old["observation"] != observation.data
                    or old["intent"] != intent
                ):
                    raise GuardError("observation identifier already has a different decision")
                return cid
            if self._decision(db, sid, oid):
                raise GuardError("observation identifier already has a non-executable decision")
            if session["paused"] or self._uncertain(db, sid):
                raise GuardError("session paused or reconciliation required")
            if db.execute(_ACTIVE_EXISTS_SQL, (sid,)).fetchone():
                raise GuardError("an active order already exists")
            if not self._fresh(session, observation.observed_at):
                raise GuardError("observation is stale or future-dated")
            if deadline is not None and session["db_now"] > deadline:
                raise GuardError("submission deadline already expired")
            if qty * limit > Decimal(session["config"]["max_order_notional"]):
                raise GuardError("order notional exceeds cap")
            buy, sell = self._reservations(db, sid)
            if (side == "buy" and qty * limit > session["cash"] - buy) or (
                side == "sell" and qty > session["position"] - sell
            ):
                raise GuardError("insufficient unreserved assets")
            db.execute(
                "INSERT INTO agents_order "
                "(client_id,session_id,observation_id,observed_at,side,quantity,limit_price,state,submission_deadline) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,'queued',%s)",
                (cid, sid, oid, observation.observed_at, side, qty, limit, deadline),
            )
            timing = {"submission_deadline": deadline.astimezone(timezone.utc).isoformat()} if deadline else {}
            self._audit(
                db, sid, "queued", client_order_id=cid, observation_id=oid,
                observed_at=observation.observed_at.isoformat(), observation=observation.data,
                intent=intent, side=side, quantity=str(qty), limit_price=str(limit), risk="allow", **timing,
            )
            return cid

    @staticmethod
    def _reservations(db, sid):
        row = db.execute(_RESERVATIONS_SQL, (sid,)).fetchone()
        return row["buy"], row["sell"]

    def dispatch_one(self, lease: Lease, venue: PaperVenue, *, only_client_id: str | None = None) -> str | None:
        """Attempt one queued order and return its ID, or None if no request was sent.

        An ID is not a success acknowledgment. The associated order may need
        reconciliation. Never automatically retry a dispatch.
        """
        sid = lease.session_id
        target = _identifier(only_client_id) if only_client_id is not None else None
        with self._transaction() as db:
            session = self._fence(db, lease)
            if session["paused"] or self._uncertain(db, sid):
                return None
            row = db.execute(
                "SELECT * FROM agents_order WHERE session_id=%s AND state='queued' "
                "AND (%s::text IS NULL OR client_id=%s) ORDER BY observed_at,client_id LIMIT 1",
                (sid, target, target),
            ).fetchone()
            if row is None:
                return None
            cid = row["client_id"]
            if self._cancel_before_send(db, session, row):
                return None
            db.execute("UPDATE agents_order SET state='uncertain',dispatch_stage='prepared' WHERE client_id=%s",
                       (cid,))
            self._audit(db, sid, "dispatch_prepared", client_order_id=cid, lease_epoch=lease.epoch)
        # Preparation is durable but grants no permission to contact the venue.
        # Only the preparing invocation can proceed through this second fence.
        with self._transaction() as db:
            session = self._fence(db, lease)
            current = self._find(db, sid, cid)
            if current["state"] != "uncertain" or not self._preparation_seq(db, current):
                return None
            if self._cancel_before_send(db, session, current):
                return None
            if current["reconcile_needed"]:
                return None
            db.execute("UPDATE agents_order SET dispatch_stage='authorized' WHERE client_id=%s", (cid,))
            self._audit(db, sid, "dispatch_marked", client_order_id=cid)
        # Only after the authorization commits may this invocation send.
        # Keep the session lock across the bounded request, as before.
        preflight_stage = None
        with self._transaction() as db:
            session = self._fence(db, lease)
            current = self._find(db, sid, cid)
            if current["state"] != "uncertain" or current["dispatch_stage"] != "authorized":
                return None
            if self._cancel_before_send(db, session, current):
                return None
            if current["reconcile_needed"]:
                return None
            order = self._order(session, current)
            try:
                reply = venue.submit(order)
            except VenueSubmissionExpired:
                self._fence(db, lease)
                self._cancel_unsent(db, current, "submission_deadline_expired")
                return None
            except VenueAccountMismatch:
                # The adapter's pinned account read proved no submit was
                # attempted. Quarantine and release only this unsent order,
                # together under the same lease and transaction.
                session = self._fence(db, lease)
                self._quarantine_account(db, session)
                self._cancel_unsent(db, current, "venue_account_mismatch")
                return None
            except VenuePreflightFailed as exc:
                # The adapter positively located the failure before POST. The
                # authorization remains ambiguous unless this proof commits
                # under the current lease in the same transaction as release.
                self._fence(db, lease)
                preflight_stage = exc.stage
                self._cancel_unsent(db, current, f"venue_preflight_{preflight_stage}")
            except VenueRejected:
                reply = VenueOrder(cid, order.symbol, "rejected", ZERO)
            except VenueError:
                self._fence(db, lease)
                self._pause(db, sid, "dispatch_uncertain")
                return cid
            if preflight_stage is None:
                self._fence(db, lease)
                self._apply(db, session, current, reply)
        if preflight_stage is not None:
            # Alert on real read outages without publishing provider details or
            # claiming a cancellation before its fenced transaction commits.
            _LOG.warning("paper_submission_preflight_failed stage=%s", preflight_stage)
            return None
        return cid

    def _cancel_before_send(self, db, session, row) -> bool:
        sid, cid = row["session_id"], row["client_id"]
        if session["paused"]:
            db.execute("UPDATE agents_order SET state='canceled',reconcile_needed=false WHERE client_id=%s", (cid,))
            self._audit(db, sid, "dispatch_unmarked", client_order_id=cid, reason="paused_before_submit",
                        state="canceled")
            return True
        if not self._fresh(session, row["observed_at"]):
            self._cancel_unsent(db, row, "stale_observation")
            return True
        deadline = row["submission_deadline"]
        if deadline is not None and session["db_now"].astimezone(timezone.utc) > deadline.astimezone(timezone.utc):
            self._cancel_unsent(db, row, "submission_deadline_expired")
            return True
        return False

    def _cancel_unsent(self, db, row, reason: str) -> None:
        cid = row["client_id"]
        db.execute("UPDATE agents_order SET state='canceled',reconcile_needed=false WHERE client_id=%s", (cid,))
        self._audit(db, row["session_id"], "unsent_canceled", client_order_id=cid, reason=reason)

    @staticmethod
    def _preparation_seq(db, row) -> int | None:
        if (row["state"] != "uncertain" or row["dispatch_stage"] != "prepared"
                or row["filled"] or row["notional"] or row["venue_id"] is not None):
            return None
        evidence = db.execute(
            "SELECT count(*) FILTER (WHERE kind='dispatch_prepared') AS prepared_count, "
            "max(seq) FILTER (WHERE kind='dispatch_prepared') AS preparation_seq, "
            "count(*) FILTER (WHERE kind<>'dispatch_prepared') AS contradictory "
            "FROM agents_journal WHERE session_id=%s AND payload->>'client_order_id'=%s "
            "AND kind IN ('dispatch_prepared','dispatch_marked','venue_update','venue_result_rejected',"
            "'cancel_marked','ttl_cancel','dispatch_unmarked','unsent_canceled')",
            (row["session_id"], row["client_id"]),
        ).fetchone()
        if evidence["prepared_count"] == 1 and not evidence["contradictory"]:
            return evidence["preparation_seq"]
        return None

    def operator_resolve_unsent(self, lease: Lease, client_id: str, *, operator: str) -> dict:
        """Cancel only a paused order with durable preparation but no authorization."""
        sid, cid, actor = lease.session_id, _identifier(client_id), _identifier(operator)
        with self._transaction() as db:
            session = self._fence(db, lease)
            row = self._find(db, sid, cid)
            if row is None:
                raise GuardError("unknown order")
            if not session["paused"]:
                raise GuardError("pause the paper session before resolving an unsent order")
            seq = self._preparation_seq(db, row)
            if seq is None:
                raise GuardError("order is not provably unsent; check status and reconciliation outcome")
            db.execute("UPDATE agents_order SET state='canceled',reconcile_needed=false "
                       "WHERE session_id=%s AND client_id=%s", (sid, cid))
            self._audit(db, sid, "dispatch_unmarked", client_order_id=cid, reason="never_authorized",
                        state="canceled", operator=actor, preparation_seq=seq)
            return {"client_order_id": cid, "state": "canceled", "paused": session["paused"], "preparation_seq": seq}

    def reconcile(self, lease: Lease, venue: PaperVenue) -> int:
        """Reconcile active IDs and check at most one recent known-unsent tombstone."""
        sid = lease.session_id
        with self._bounded() as db:
            session = self._fence(db, lease)
            max_age = session["config"].get("max_open_order_age_seconds")
            ids = [
                r["client_id"] for r in db.execute(
                    "SELECT client_id FROM agents_order WHERE session_id=%s AND state IN ('uncertain','open') "
                    "ORDER BY observed_at,client_id",
                    (sid,),
                ).fetchall()
            ]
        accepted = 0
        for cid in ids:
            with self._bounded() as db:
                session = self._fence(db, lease)
                row = self._find(db, sid, cid)
                if row["state"] not in ("uncertain", "open"):
                    continue
                applied, _ = self._reconcile_order(db, session, row, lease, venue)
                accepted += applied
        # Give active reconciliation priority; a resolved-order read can
        # quarantine before TTL cancellation or any subsequent poll decision.
        with self._bounded() as db:
            session = self._fence(db, lease)
            if session["pause_reason"] not in _HARD_QUARANTINES:
                resolved = db.execute(_RESOLVED_WATCH_SQL, {"sid": sid, "now": session["db_now"]}).fetchone()
                if resolved is not None:
                    outcome = self._check_resolved_preparation(db, session, resolved, lease, venue)
                    self._audit(db, sid, "resolved_unsent_watch", client_order_id=resolved["client_id"],
                                outcome=outcome)
        if max_age is not None:
            self._cancel_expired_order(lease, venue, max_age)
        return accepted

    def operator_reconcile_order(
        self, lease: Lease, client_id: str, venue: PaperVenue | None, *, operator: str,
    ) -> dict:
        """Check exactly one order without canceling, submitting or resuming."""
        sid, cid, actor = lease.session_id, _identifier(client_id), _identifier(operator)
        with self._transaction() as db:
            session = self._fence(db, lease)
            row = self._find(db, sid, cid)
            if row is None:
                raise GuardError("unknown order")
            state = row["state"]
            if state in TERMINAL:
                if row["reconcile_needed"]:
                    outcome = "terminal_reconciliation_required"
                elif self._is_resolved_preparation(db, row):
                    outcome = self._check_resolved_preparation(db, session, row, lease, venue)
                else:
                    outcome = "already_terminal"
            else:
                if state not in ("uncertain", "open") or venue is None:
                    raise GuardError("reconciliation requires a dispatched order and a paper venue")
                _, outcome = self._reconcile_order(db, session, row, lease, venue)
                row = self._find(db, sid, cid)
            self._audit(db, sid, "operator_action", action="reconcile", operator=actor, client_order_id=cid,
                        result=outcome)
            return {"client_order_id": cid, "state": row["state"], "outcome": outcome,
                    "confirmed": outcome in {"already_terminal", "venue_terminal", "venue_open",
                                             "resolved_unsent_no_report"}}

    @staticmethod
    def _is_resolved_preparation(db, row) -> bool:
        if row["state"] != "canceled" or row["dispatch_stage"] != "prepared":
            return False
        return db.execute(
            "SELECT 1 FROM agents_journal WHERE session_id=%s AND payload->>'client_order_id'=%s "
            "AND kind='dispatch_unmarked' AND payload->>'reason'='never_authorized' LIMIT 1",
            (row["session_id"], row["client_id"]),
        ).fetchone() is not None

    def _check_resolved_preparation(self, db, session, row, lease, venue) -> str:
        # A report about a provably unsent order contradicts our account
        # assumptions. Quarantine; do not apply it or change the reservation.
        if venue is None:
            raise GuardError("checking a resolved order requires a paper venue")
        sid, cid = row["session_id"], row["client_id"]
        try:
            found = venue.lookup(cid, session["config"]["symbol"]) is not None
        except VenueAccountMismatch:
            session = self._fence(db, lease)
            self._quarantine_account(db, session)
            return "venue_mismatch"
        except VenueOrderReportUnusable:
            # The pinned account returned the watched ID. Its other fields
            # need not be usable to contradict a never-authorized resolution.
            found = True
        except VenueError:
            self._fence(db, lease)
            return "lookup_unavailable"
        self._fence(db, lease)
        if not found:
            return "resolved_unsent_no_report"
        self._pause(db, sid, "venue_mismatch")
        self._audit(db, sid, "venue_result_rejected", client_order_id=cid, reason="resolved_unsent_has_venue_report")
        return "unexpected_venue_report"

    def _reconcile_order(self, db, session, row, lease, venue):
        sid, cid = row["session_id"], row["client_id"]
        if row["dispatch_stage"] == "prepared":
            known = self._preparation_seq(db, row) is not None
            if not known:
                if session["pause_reason"] not in _HARD_QUARANTINES:
                    self._pause(db, sid, "dispatch_evidence_mismatch")
                return False, "dispatch_evidence_mismatch"
            if not session["paused"]:
                self._pause(db, sid, "dispatch_not_authorized")
            return False, "known_unsent"
        failure = "lookup_missing"
        try:
            reply = venue.lookup(cid, session["config"]["symbol"])
        except VenueAccountMismatch:
            session = self._fence(db, lease)
            self._quarantine_account(db, session)
            db.execute("UPDATE agents_order SET reconcile_needed=true WHERE session_id=%s AND client_id=%s",
                       (sid, cid))
            return False, "venue_mismatch"
        except VenueError:
            reply = None
            failure = "lookup_unavailable"
        self._fence(db, lease)
        if reply is None:
            # Even a successful 404 does not prove a timed-out POST will never arrive.
            db.execute("UPDATE agents_order SET reconcile_needed=true WHERE session_id=%s AND client_id=%s",
                       (sid, cid))
            if session["pause_reason"] not in _HARD_QUARANTINES | {"balance_mismatch", "cancel_uncertain"}:
                reason = "cancel_uncertain" if self._cancel_is_pending(db, row) else "dispatch_uncertain"
                self._pause(db, sid, reason)
            return False, failure

        canceled_pending = self._cancel_is_pending(db, row)
        applied = self._apply(db, session, row, reply)
        if not applied:
            return False, "venue_report_unconfirmed"
        if reply.status in TERMINAL:
            return True, "venue_terminal"
        if canceled_pending:
            self._pause_cancel_pending(db, sid)
        if canceled_pending or session["pause_reason"] == "cancel_uncertain":
            return True, "cancel_unconfirmed"
        return True, "venue_open"

    @staticmethod
    def _cancel_is_pending(db, row) -> bool:
        if not row["reconcile_needed"] or row["state"] != "open":
            return False
        previous = db.execute(
            "SELECT kind FROM agents_journal WHERE session_id=%s AND payload->>'client_order_id'=%s "
            "AND kind IN ('cancel_marked','ttl_cancel','ttl_cancel_skipped','venue_update') "
            "ORDER BY seq DESC LIMIT 1", (row["session_id"], row["client_id"]),
        ).fetchone()
        return previous is not None and previous["kind"] in {"cancel_marked", "ttl_cancel"}

    def _cancel_expired_order(self, lease: Lease, venue: PaperVenue, max_age: int) -> None:
        # Age starts at the durable dispatch marker, not the market bar time.
        # Only one automatic attempt is allowed per order, even after restart.
        sid = lease.session_id
        with self._bounded() as db:
            session = self._fence(db, lease)
            if session["paused"]:
                return
            row = db.execute(
                "SELECT o.client_id FROM agents_order o " + _ORDER_AGE_JOIN +
                "WHERE o.session_id=%s AND o.state='open' AND NOT o.reconcile_needed "
                "AND j.recorded_at<=%s-make_interval(secs=>%s) AND " + _TTL_ATTEMPT_AVAILABLE +
                "ORDER BY j.recorded_at,o.client_id LIMIT 1",
                (sid, session["db_now"], max_age),
            ).fetchone()
        if row:
            self._cancel(lease, row["client_id"], venue, operator=None, automatic=True)

    def cancel_order(
        self, lease: Lease, client_id: str, venue: PaperVenue | None = None, *, operator: str | None = None,
    ) -> bool:
        """Compatibility API: true only for confirmed canceled state."""
        return self.operator_cancel_order(lease, client_id, venue, operator=operator).canceled

    def operator_cancel_order(
        self, lease: Lease, client_id: str, venue: PaperVenue | None = None, *, operator: str | None = None,
    ) -> CancelResult:
        """Explicit operator action that distinguishes a no-op from uncertainty."""
        actor = _identifier(operator) if operator is not None else None
        return self._cancel(lease, _identifier(client_id), venue, operator=actor, automatic=False)

    def _cancel(
        self, lease: Lease, cid: str, venue: PaperVenue | None, *, operator: str | None, automatic: bool,
    ) -> CancelResult:
        sid = lease.session_id
        with self._bounded() as db:
            session = self._fence(db, lease)
            row = self._find(db, sid, cid)
            if row is None:
                raise GuardError("unknown order")
            if automatic and (session["paused"] or row["state"] != "open" or row["reconcile_needed"]):
                return CancelResult(row["state"], "unconfirmed")
            if row["state"] in TERMINAL:
                if operator is not None:
                    self._audit(db, sid, "operator_action", action="cancel", client_order_id=cid,
                                operator=operator, result="already_terminal")
                return CancelResult(row["state"], "already_terminal")
            if row["state"] == "uncertain":
                raise GuardError("reconcile dispatch before canceling")
            if row["state"] == "queued":
                db.execute("UPDATE agents_order SET state='canceled' WHERE client_id=%s", (cid,))
                self._audit(db, sid, "unsent_canceled", client_order_id=cid, reason="operator", operator=operator)
                return CancelResult("canceled", "canceled")
            if row["reconcile_needed"]:
                raise GuardError("reconcile previous venue operation before canceling")
            if venue is None:
                raise GuardError("paper venue required for a dispatched order")
            if automatic and db.execute(
                "SELECT 1 FROM agents_order o WHERE o.session_id=%s AND o.client_id=%s AND " + _TTL_ATTEMPT_AVAILABLE,
                (sid, cid),
            ).fetchone() is None:
                return CancelResult(row["state"], "unconfirmed")
            # Reserve and journal cancellation before network I/O. A crash
            # after venue acceptance leaves reconciliation required on restart,
            # and an automatic TTL request is never resent blindly.
            db.execute("UPDATE agents_order SET reconcile_needed=true WHERE client_id=%s", (cid,))
            self._audit(db, sid, "ttl_cancel" if automatic else "cancel_marked",
                        client_order_id=cid, operator=operator)
        # A bounded wait failing here leaves the committed cancel marker with
        # reconcile_needed set and no request sent; reconciliation resolves it.
        with self._bounded() as db:
            session = self._fence(db, lease)
            row = self._find(db, sid, cid)
            if row["state"] in TERMINAL:
                return CancelResult(row["state"], "terminal_during_cancel")
            if row["state"] != "open" or not row["reconcile_needed"]:
                return CancelResult(row["state"], "unconfirmed")
            if automatic and session["paused"]:
                # The same fenced worker knows it did not send a request.
                # This durable skip allows a later tick after explicit resume.
                db.execute("UPDATE agents_order SET reconcile_needed=false WHERE client_id=%s", (cid,))
                self._audit(db, sid, "ttl_cancel_skipped", client_order_id=cid, reason="paused_before_cancel")
                return CancelResult(row["state"], "unconfirmed")
            try:
                reply = venue.cancel(cid, session["config"]["symbol"])
            except VenueAccountMismatch:
                session = self._fence(db, lease)
                self._quarantine_account(db, session)
                return CancelResult(row["state"], "unconfirmed")
            except VenueError:
                self._fence(db, lease)
                self._pause_cancel_pending(db, sid)
                return CancelResult(row["state"], "unconfirmed")
            self._fence(db, lease)
            accepted = self._apply(db, session, row, reply)
            if not accepted or reply.status not in TERMINAL:
                # Acceptance of a cancel request is not a terminal order.
                db.execute("UPDATE agents_order SET reconcile_needed=true WHERE client_id=%s", (cid,))
                self._pause_cancel_pending(db, sid)
                current = self._find(db, sid, cid)
                return CancelResult(current["state"], "unconfirmed")
            return CancelResult(reply.status, "canceled" if reply.status == "canceled" else "terminal_during_cancel")

    def _pause_cancel_pending(self, db, sid) -> None:
        if self._session(db, sid)["pause_reason"] not in _HARD_QUARANTINES | {"balance_mismatch"}:
            self._pause(db, sid, "cancel_uncertain")

    def reconcile_balances(self, lease: Lease, cash: Decimal, position: Decimal) -> bool:
        """Verify account state supplied by a trusted dedicated paper-account poll."""
        cash, position = _amount(cash), _amount(position)
        sid = lease.session_id
        with self._bounded() as db:
            current = self._fence(db, lease)
            matched = (cash, position) == (current["cash"], current["position"])
            self._audit(db, sid, "balance_check", matched=matched, cash=str(cash), position=str(position))
            if not matched:
                if current["pause_reason"] not in _HARD_QUARANTINES:
                    self._pause(db, sid, "balance_mismatch")
            elif current["pause_reason"] == "balance_mismatch":
                db.execute(
                    "UPDATE agents_session SET pause_reason='balance_reconciled' WHERE session_id=%s", (sid,)
                )
            return matched

    def _apply(self, db, session, row, reply: VenueOrder) -> bool:
        sid, cid = row["session_id"], row["client_id"]
        try:
            update = self._validated_fill(session, row, reply)
        except (AttributeError, GuardError):
            self._pause(db, sid, "venue_mismatch")
            self._audit(db, sid, "venue_result_rejected", client_order_id=cid)
            return False
        if update is None:
            return not row["reconcile_needed"] and row["state"] != "uncertain"
        state, filled, notional, cash, position = update
        venue_id = reply.venue_order_id or row["venue_id"]
        if not row["reconcile_needed"] and (state, filled, notional, venue_id) == (
            row["state"], row["filled"], row["notional"], row["venue_id"],
        ):
            return True
        db.execute(
            "UPDATE agents_order SET state=%s,filled=%s,notional=%s,venue_id=%s,reconcile_needed=false "
            "WHERE client_id=%s",
            (state, filled, notional, venue_id, cid),
        )
        db.execute(
            "UPDATE agents_session SET cash=%s,position=%s WHERE session_id=%s",
            (cash, position, sid),
        )
        self._audit(db, sid, "venue_update", client_order_id=cid, state=state,
                    filled_quantity=str(filled), fill_notional=str(notional), venue_order_id=venue_id)
        return True

    @staticmethod
    @_exact
    def _validated_fill(session, row, reply: VenueOrder):
        if (
            reply.client_order_id != row["client_id"]
            or reply.symbol != session["config"]["symbol"]
            or reply.status not in ("open", "partially_filled", *TERMINAL)
            or (reply.venue_order_id is not None and _identifier(reply.venue_order_id) != reply.venue_order_id)
            or (row["venue_id"] and reply.venue_order_id and row["venue_id"] != reply.venue_order_id)
        ):
            raise GuardError("venue identity or state mismatch")
        filled = _amount(reply.filled_quantity)
        if filled > row["quantity"] or (reply.status == "filled") != (filled == row["quantity"]):
            raise GuardError("venue quantity mismatch")
        if reply.status == "rejected" and filled:
            raise GuardError("rejected venue order has a fill")
        if filled < row["filled"]:
            if reply.status in TERMINAL:
                raise GuardError("terminal report would roll back fills")
            return None  # Out-of-order nonterminal snapshot.
        notional = filled * _amount(reply.average_fill_price, positive=True) if filled else ZERO
        delta_qty, delta_cash = filled - row["filled"], notional - row["notional"]
        if delta_cash < ZERO or (not delta_qty and delta_cash):
            raise GuardError("venue cumulative fill disagreement")
        buy = row["side"] == "buy"
        limit = delta_qty * row["limit_price"]
        if delta_qty and (not delta_cash or (buy and delta_cash > limit) or (not buy and delta_cash < limit)):
            raise GuardError("venue fill violates order limit")
        cash = session["cash"] + (-delta_cash if buy else delta_cash)
        position = session["position"] + (delta_qty if buy else -delta_qty)
        if cash < ZERO or position < ZERO:
            raise GuardError("venue fill violates ledger balance")
        return ("open" if reply.status == "partially_filled" else reply.status), filled, notional, cash, position
