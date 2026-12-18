"""One guarded decision cycle for a dedicated paper account.

The caller supplies a trusted, closed observation and dedicated balance snapshot.
This module is not a continuous market-data scheduler and creates no credentials.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import ROUND_DOWN, Decimal, localcontext
from hashlib import sha256
from typing import Literal

from .model_gateway import Failure
from .paper import Bar, DecisionProvider, Proposal, Snapshot, decimal_text
from .runtime import GuardError, Lease, LeaseLost, ModelStopReason, Observation, PaperRuntime
from .venue_contract import PaperVenue

ACTIVE = {"queued", "uncertain", "open", "partially_filled"}
D = Decimal
SAFE_PROVIDER_ERROR_TYPES = (AttributeError, KeyError, OSError, RuntimeError, TimeoutError, TypeError, ValueError)


class InvalidObservation(GuardError):
    """Malformed tick data rejected before any decision or submission."""


@dataclass(frozen=True)
class PaperBalances:
    account_id: str
    cash: Decimal
    quantity: Decimal


@dataclass(frozen=True)
class DecisionInput:
    symbol: str
    bar: Bar
    bar_index: int
    buy_limit: Decimal
    sell_limit: Decimal
    quote_time: datetime
    market_open: bool


@dataclass(frozen=True)
class RiskLimits:
    max_weight: Decimal
    quantity_step: Decimal
    price_step: Decimal
    quote_age_seconds: int = 30


@dataclass(frozen=True)
class CycleResult:
    state: Literal["hold", "reject", "queued", "waiting", "skipped"]
    reason: str
    client_order_id: str | None = None
    error_class: str | None = None


def _valid_decimal(v: object, *, positive: bool = True) -> bool:
    return (
        isinstance(v, Decimal)
        and v.is_finite()
        and (v > 0 if positive else v >= 0)
        and v <= D("999999999999")
        and -12 <= v.as_tuple().exponent <= 12
    )


def _aware(d: object) -> bool:
    return isinstance(d, datetime) and d.utcoffset() is not None


def _receipt(
    provider, snapshot: Snapshot, *, runtime: PaperRuntime, lease: Lease, obs_id: str,
) -> tuple[Proposal, dict]:
    # The gateway receipt is deliberately reduced to bounded, named fields.
    # Do not log raw prompts, provider responses, exception text or secrets.
    def safe_hash(v):
        return v if isinstance(v, str) and len(v) == 64 and all(c in "0123456789abcdef" for c in v) else None

    def provider_failure(exc: Exception) -> tuple[Proposal, dict]:
        # A dynamically named exception subclass could itself contain private
        # input, so persist only names from known, static exception types.
        name = next((cls.__name__ for cls in SAFE_PROVIDER_ERROR_TYPES if type(exc) is cls), "Exception")
        return Proposal(None), {"provider_failed": True, "provider_failure_type": name}

    try:
        decide = getattr(provider, "decide", None)
        budget = getattr(provider, "persistent_budget", None) if callable(decide) else None
    except Exception as exc:
        return provider_failure(exc)
    # Runtime/store exceptions must reach the poller, not masquerade as
    # provider errors. A failed reservation never triggers a provider request.
    if budget is not None:
        denial = runtime.reserve_model_call_with_reason(lease, obs_id, *budget)
        if denial is not None:
            meta = {"provider_failed": True, "provider_budget_denied": True}
            if isinstance(denial, ModelStopReason):
                meta["model_stop_reason"] = denial.value
            return Proposal(None), meta

    if not callable(decide):
        try:
            return Proposal.from_value(provider.propose(snapshot)), {}
        except Exception as exc:
            return provider_failure(exc)

    try:
        record = decide(snapshot)
        receipt = record.receipt
    except Exception as exc:
        # A committed reservation without a receipt stays charged and visible.
        return provider_failure(exc)
    status = runtime.record_model_receipt(lease, obs_id, receipt) if budget is not None else None
    try:
        failure = getattr(receipt, "failure", None)
        if status == "overage":
            failure = Failure.USAGE_EXCEEDED
        meta = {
            "provider_request_sha256": safe_hash(getattr(receipt, "request_sha256", None)),
            "provider_config_sha256": safe_hash(getattr(receipt, "config_sha256", None)),
            "provider_failed": (
                failure not in (None, "", "none") or status in ("unmatched", "usage_unknown", "not_sent")
            ),
            "provider_failure_reason": failure.value if isinstance(failure, Failure) else None,
        }
        if status is not None:
            meta["provider_receipt_status"] = status
        if meta["provider_failed"]:
            return Proposal(None), meta
        return Proposal.from_value(record.proposal.as_record()), meta
    except Exception as exc:
        return provider_failure(exc)


def run_cycle(
    runtime: PaperRuntime,
    lease: Lease,
    venue: PaperVenue,
    provider: DecisionProvider,
    market: DecisionInput,
    balances: PaperBalances,
    limits: RiskLimits,
    *,
    now: datetime | None = None,
) -> CycleResult:
    """Evaluate one bar after the caller has reconciled orders and read fresh balances."""
    use_wall_clock = now is None
    now = datetime.now(timezone.utc) if use_wall_clock else now
    if (
        not isinstance(market.symbol, str)
        or type(market.bar_index) is not int
        or market.bar_index < 0
        or not _aware(now)
        or not _aware(market.bar.timestamp)
        or not _aware(market.quote_time)
        or type(market.market_open) is not bool
        or not all(_valid_decimal(n) for n in (
            market.bar.open, market.bar.close, market.buy_limit, market.sell_limit,
            limits.quantity_step, limits.price_step,
        ))
        or not _valid_decimal(limits.max_weight, positive=False)
        or limits.max_weight > 1
        or type(limits.quote_age_seconds) is not int
        or not 1 <= limits.quote_age_seconds <= 300
        or not _valid_decimal(balances.cash, positive=False)
        or not _valid_decimal(balances.quantity, positive=False)
    ):
        raise InvalidObservation("invalid closed observation, account snapshot or risk limits")
    session_id = lease.session_id
    sess = runtime.active_status(session_id)
    cfg = sess["config"]
    if (
        market.symbol != cfg["symbol"]
        or not balances.account_id
        or balances.account_id != cfg.get("paper_account_id")
        or balances.account_id != getattr(venue, "paper_account_id", balances.account_id)
    ):
        raise GuardError("market or paper-account identity does not match the session")
    if sess["paused"]:
        return CycleResult("waiting", "paused")

    if not market.market_open:
        return CycleResult("waiting", "market_closed")
    now_utc = now.astimezone(timezone.utc)
    bar_time = market.bar.timestamp.astimezone(timezone.utc)
    quote_time = market.quote_time.astimezone(timezone.utc)
    bar_age = (now_utc - bar_time).total_seconds()
    quote_age = (now_utc - quote_time).total_seconds()
    if not 0 <= bar_age <= cfg["max_observation_age_seconds"] or not 0 <= quote_age <= limits.quote_age_seconds:
        return CycleResult("waiting", "stale_or_future_data")
    if quote_time < bar_time or market.sell_limit > market.buy_limit:
        return CycleResult("waiting", "inconsistent_quote")

    states = {x["state"] for x in sess["active_orders"]}
    if states & ACTIVE:
        # Restart recovery reconciles external orders but does not silently send
        # a queued order sized against an earlier quote. An operator can cancel
        # the pending outbox entry and continue on a new closed bar.
        return CycleResult("waiting", "outbox_or_order_pending")
    if not runtime.reconcile_balances(lease, balances.cash, balances.quantity):
        return CycleResult("waiting", "balance_mismatch")

    time = bar_time.isoformat()
    obs_id = sha256(f"{market.symbol}|{time}".encode()).hexdigest()
    if runtime.observation_seen(session_id, obs_id):
        return CycleResult("skipped", "already_decided")
    with localcontext() as ctx:
        ctx.prec = 64
        cash, quantity = sess["cash"], sess["position"]
        equity = cash + quantity * market.bar.close
        snap = Snapshot(market.symbol, market.bar_index, market.bar, cash, quantity, equity)
        obs = Observation(obs_id, market.bar.timestamp, {
            "symbol": market.symbol,
            "bar_index": market.bar_index,
            "open": decimal_text(market.bar.open),
            "close": decimal_text(market.bar.close),
            "cash": decimal_text(cash),
            "quantity": decimal_text(quantity),
            "equity": decimal_text(equity),
            "buy_limit": decimal_text(market.buy_limit),
            "sell_limit": decimal_text(market.sell_limit),
            "quote_time": quote_time.isoformat(),
            "policy_cap": decimal_text(limits.max_weight),
        })
        proposal, meta = _receipt(provider, snap, runtime=runtime, lease=lease, obs_id=obs_id)
        intent = {**proposal.as_record(), **meta}

        def halt(state, reason):
            runtime.record_decision(lease, obs, intent, state, reason)
            return CycleResult(state, reason)

        if meta.get("provider_failure_reason") == Failure.USAGE_EXCEEDED.value:
            return halt("hold", "model_usage_exceeded")
        if meta.get("provider_failed"):
            return halt("hold", "provider_failure")
        quote_age_after_model = (datetime.now(timezone.utc) - quote_time).total_seconds()
        if use_wall_clock and quote_age_after_model > limits.quote_age_seconds:
            return halt("hold", "quote_expired_during_decision")
        if proposal.target_weight is None:
            return halt("hold", "policy_hold")
        if proposal.target_weight > limits.max_weight:
            return halt("reject", "weight_cap")
        desired = (equity * proposal.target_weight / market.bar.close)
        desired = (desired / limits.quantity_step).to_integral_value(rounding=ROUND_DOWN) * limits.quantity_step
        delta = desired - quantity
        size = (abs(delta) / limits.quantity_step).to_integral_value(rounding=ROUND_DOWN) * limits.quantity_step
        if not size:
            return halt("hold", "below_quantity_step")
        side = "buy" if delta > 0 else "sell"
        price = market.buy_limit if side == "buy" else market.sell_limit
        if price % limits.price_step:
            return halt("reject", "price_tick")
        if side == "buy" and (quantity + size) * price > (cash + quantity * price) * limits.max_weight:
            return halt("reject", "estimated_fill_weight_cap")
        try:
            cid = runtime.queue(lease, obs, side, size, price, intent,
                                quote_deadline=quote_time + timedelta(seconds=limits.quote_age_seconds))
        except LeaseLost:
            raise
        except GuardError:
            return halt("reject", "runtime_guard")
    dispatched = runtime.dispatch_one(lease, venue, only_client_id=cid)
    if dispatched is not None and dispatched != cid:
        raise GuardError("dispatch returned a different client order ID")
    # One snapshot for the order and the pause flag, as status() gave before.
    view = runtime.order_status(session_id, cid)
    order = view["order"]
    if order is None:
        raise GuardError("order missing after queue")
    state = order["state"]
    if state == "canceled":
        return CycleResult("skipped", order.get("cancel_reason") or "order_canceled", cid)
    if state == "rejected":
        return CycleResult("reject", "venue_rejected", cid)
    if state == "uncertain" or order.get("reconcile_needed"):
        return CycleResult("skipped", "reconciliation_required", cid)
    if state in {"open", "filled"}:
        if dispatched == cid:
            return CycleResult("queued", "approved", cid)
        return CycleResult("skipped", f"already_{state}", cid)
    if state != "queued" or dispatched is not None:
        raise GuardError("unexpected order state after dispatch")
    return CycleResult("waiting", "paused" if view["paused"] else "not_submitted", cid)
