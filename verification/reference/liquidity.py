"""Bounded Decimal oracle for FIFO sells and volume-capped execution of a bar rule."""

from collections import deque
from dataclasses import dataclass, replace
from decimal import Decimal as D

from next_open import Bar


@dataclass(frozen=True)
class Candle(Bar):
    volume: D


@dataclass(frozen=True)
class Policy:
    # Version 0 denotes next_open_v2 (unlimited liquidity).
    version: int
    carry: int = 0  # additional opens; zero selects cancel
    participation: D = D(".5")
    minimum: D = D(0)
    fill_minimum: bool = False

    def as_json(self):
        if not self.version:
            return {"model": "next_open_v2"}
        remainder = {"policy": "carry", "max_bars": self.carry} if self.carry else {"policy": "cancel"}
        return {"model": "volume_capped", "version": self.version, "participation": float(self.participation),
                "remainder": remainder, **({"min_notional_scope": "fill"} if self.fill_minimum else {})}


@dataclass(frozen=True)
class Order:
    side: str
    time: int
    remaining: D  # buy notional or sell quantity
    retries: int


class Account:
    def __init__(self):
        self.cash = D(256)
        self.lots = deque()
        self.closed = []

    @property
    def position(self):
        return sum((qty for qty, _ in self.lots), D(0))

    def fill(self, side, qty, price, fee_rate):
        fee = qty * price * fee_rate
        if side == "buy":
            self.cash -= qty * price + fee
            self.lots.append((qty, price * (1 + fee_rate)))
        else:
            self.cash += qty * price - fee
            remaining = qty
            while remaining:
                available, basis = self.lots.popleft()
                taken = min(remaining, available)
                self.closed.append(taken * (price * (1 - fee_rate) - basis))
                if taken < available:
                    self.lots.appendleft((available - taken, basis))
                remaining -= taken
        return fee


def unfillable(order, policy):
    return policy.fill_minimum and order.side == "buy" and order.remaining < policy.minimum


def simulate(bars, policy, fee_rate=D(".125")):
    """Only integer/power-of-two fixtures, 16-unit entries, no daily cap or flows."""
    account = Account()
    states, events = [], []
    previous = signal = pending = None
    for bar in bars:
        capacity = previous.volume * policy.participation if previous and policy.version else D("Infinity")

        def record(order, status, quantity=D(0), fee=D(0), *, bar=bar):
            events.append(dict(signal_time=order.time, execution_time=bar.timestamp, side=order.side,
                               status=status, price=bar.open, quantity=quantity, fee=fee, cash=account.cash))

        def execute(order, *, fresh, bar=bar):
            nonlocal capacity
            buy = order.side == "buy"
            desired = order.remaining / bar.open if buy else order.remaining
            if (buy or fresh) and desired * bar.open < policy.minimum:
                record(order, "below_min_notional")
                return order, False
            if buy and order.remaining * (1 + fee_rate) > account.cash:
                record(order, "insufficient_cash")
                return order, False
            qty = min(desired, capacity)
            if policy.fill_minimum and qty * bar.open < policy.minimum:
                return order, True
            if qty:
                fee = account.fill(order.side, qty, bar.open, fee_rate)
                record(order, "filled" if qty == desired else "partial", qty, fee)
                capacity -= qty
            if qty == desired:
                return None, True
            return replace(order, remaining=(desired - qty) * (bar.open if buy else 1)), True

        if pending:
            opposite = signal is not None and signal != pending.side
            same = signal == pending.side
            if opposite and policy.version >= 2:
                record(pending, "cancelled")
                pending = None
            else:
                pending, _ = execute(pending, fresh=False)
                if pending:
                    expires = pending.retries == 1 or unfillable(pending, policy)
                    if expires or opposite:
                        record(pending, "expired" if expires else "cancelled")
                        pending = None
                    else:
                        pending = replace(pending, retries=pending.retries - 1)
            if same:
                signal = None
        if signal:
            size = D(16) if signal == "buy" else account.position
            if size:
                fresh = Order(signal, previous.timestamp, size, policy.carry)
                remainder, accepted = execute(fresh, fresh=True)
                if remainder and accepted:
                    if policy.carry and not unfillable(remainder, policy):
                        pending = remainder
                    else:
                        record(remainder, "expired")
        signal = None
        if bar.close > bar.open:
            signal = "buy"
        elif bar.close < bar.open and account.position:
            signal = "sell"
        states.append(dict(timestamp=bar.timestamp, cash=account.cash, position=account.position,
                           equity=account.cash + account.position * bar.close, signal=signal, pending=pending,
                           realized=sum(account.closed, D(0)),
                           unrealized=sum((qty * (bar.close - basis) for qty, basis in account.lots), D(0))))
        previous = bar
    return states, events, account.closed
