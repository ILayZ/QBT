"""Independent, test-only reference for hourly, single-account next-open buys."""

from collections import deque
from dataclasses import dataclass
from decimal import Context, Decimal, ROUND_HALF_EVEN, localcontext

D = Decimal
ZERO = D(0)


@dataclass(frozen=True)
class Plan:
    strategy: str
    capital: Decimal
    amount: Decimal
    fee: Decimal
    slippage: Decimal
    minimum: Decimal
    limit: Decimal
    include_fees: bool = False
    interval: int = 1
    lookback: int = 2
    drop: Decimal = D("0.1")


@dataclass(frozen=True)
class Bar:
    timestamp: int  # UTC epoch seconds
    open: Decimal
    close: Decimal


def interpret(plan, bars):
    """Return one trace row per observed close, including any order at its open."""
    if plan.strategy not in ("DCA", "DipDCA"):
        raise ValueError(f"unsupported strategy {plan.strategy}")
    with localcontext(Context(prec=50, rounding=ROUND_HALF_EVEN)):
        return _trace(plan, bars)


def _trace(p, bars):
    dip = p.strategy == "DipDCA"
    cash = p.capital
    reserve = min(cash, p.amount) if dip else ZERO
    position = spent = ZERO
    pending = day = previous = None
    closes = deque(maxlen=p.lookback)
    rows = []
    for index, bar in enumerate(bars):
        if bar.timestamp % 3600 or (previous is not None and bar.timestamp != previous + 3600):
            raise ValueError("expected contiguous hourly UTC bars")
        previous = bar.timestamp
        today = bar.timestamp // 86400
        if day is not None and today != day:
            spent = ZERO
            if dip:
                reserve = min(cash, reserve + p.amount)
        day = today

        order = None
        if pending is not None:
            price = bar.open * (1 + p.slippage)
            gross_factor = 1 + p.fee
            budget_factor = gross_factor if p.include_fees else D(1)
            requested = reserve / gross_factor if dip else p.amount
            allowance = p.limit - spent
            amount = min(requested, allowance / budget_factor)
            fee = quantity = ZERO
            debit = amount * gross_factor
            if dip and amount == requested:
                debit = reserve
            if p.include_fees and amount == allowance / budget_factor:
                debit = allowance
            if dip and reserve == 0:
                status = "empty_reserve"
            elif amount == 0:
                status = "daily_limit"
            elif amount < p.minimum:
                status = "below_min_notional"
            elif debit > cash:
                status = "insufficient_cash"
            else:
                status = "filled"
                fee = amount * p.fee
                quantity = amount / price
                cash -= debit
                position += quantity
                spent += debit if p.include_fees else amount
                if dip:
                    reserve -= debit
            order = dict(signal_time=pending, execution_time=bar.timestamp, side="buy",
                         status=status, price=price, quantity=quantity, fee=fee, cash=cash)

        closes.append(bar.close)
        signal = (len(closes) == p.lookback and bar.close <= max(closes) * (1 - p.drop)
                  if dip else index % p.interval == 0)
        pending = bar.timestamp if signal else None
        rows.append(dict(timestamp=bar.timestamp, cash=cash, position=position,
                         equity=cash + position * bar.close, spent=spent, reserve=reserve,
                         pending=pending, order=order))
    return {"version": 1, "bars": rows}
