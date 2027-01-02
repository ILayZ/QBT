"""Offline RX-06 replay and observed SUI/EUR order diagnostics."""

from __future__ import annotations

import argparse
import os
from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal, localcontext
from pathlib import Path

from .lab_rx_market import BPS, SCENARIOS, MarketData, fields, label, price_decimal, read_schedule, rows, stamp
from .lab_rx_protocol import Window, prepare, utc
from .paper import InvalidInput, decimal_text, hash_bytes, json_bytes, load_json, parse_decimal, verify_digest

ZERO = Decimal(0)
ONE = Decimal(1)
PAIR = "SUI/EUR"
SIDES = ("buy", "sell")


def check(condition, message):
    if not condition:
        raise InvalidInput(message)


def amount(value):
    return parse_decimal(value, "amount")


def price(value):
    return price_decimal(value, 18)


def integer(value, minimum, maximum):
    check(type(value) is int and minimum <= value <= maximum, "invalid integer")
    return value


def report_value(value):
    if isinstance(value, Decimal):
        return decimal_text(value)
    if isinstance(value, datetime):
        return stamp(value)
    if isinstance(value, dict):
        return {key: report_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [report_value(item) for item in value]
    return value


def steps(value, increment):
    return (value // increment) * increment


def round_limit(value, side, tick):
    down = steps(value, tick)
    return down + tick if side == "sell" and value != down else down


def observed_orders(document):
    """Summarize same-key bursts without assuming a common client or strategy."""
    data = fields(document, "schema burst_seconds orders")
    check(data["schema"] == "qbt.rx.grid.observed.v1", "unknown observed order schema")
    gap = timedelta(seconds=integer(data["burst_seconds"], 1, 86_400))
    by_key = defaultdict(list)
    ids, fill_ids = set(), set()
    for raw in rows(data["orders"]):
        order = fields(raw, "id symbol at side price quantity status immediate_match fills")
        order_id, symbol, at = label(order["id"]), label(order["symbol"]), utc(order["at"])
        if symbol != PAIR:
            continue
        check(order_id not in ids, "duplicate observed order")
        ids.add(order_id)
        side, status, reject = order["side"], order["status"], order["immediate_match"]
        check(side in SIDES and status in ("rejected", "accepted", "cancelled", "filled"), "invalid observed order")
        check(type(reject) is bool and (not reject or status == "rejected"), "invalid rejection classification")
        limit, quantity = price(order["price"]), price(order["quantity"])
        filled, missing_fees = ZERO, 0
        fees = defaultdict(Decimal)
        for raw_fill in rows(order["fills"]):
            fill = fields(raw_fill, "id at quantity fees")
            fill_id = label(fill["id"])
            check(status != "rejected" and fill_id not in fill_ids and utc(fill["at"]) >= at, "invalid observed fill")
            fill_ids.add(fill_id)
            filled += price(fill["quantity"])
            if fill["fees"] is None:
                missing_fees += 1
                continue
            for raw_fee in rows(fill["fees"]):
                fee = fields(raw_fee, "currency amount")
                asset = label(fee["currency"])
                check(asset.isascii() and asset.isalnum() and asset == asset.upper(), "invalid fee currency")
                fees[asset] += amount(fee["amount"])
        check(filled <= quantity and (status != "filled" or filled == quantity), "inconsistent observed fill total")
        by_key[side, limit, quantity].append(
            {
                "at": at,
                "rejected": status == "rejected",
                "immediate_match": reject,
                "filled_units": filled,
                "partial": ZERO < filled < quantity,
                "fill_count": len(order["fills"]),
                "fee_unknown_fills": missing_fees,
                "known_fees": dict(fees),
            }
        )

    def summary(events):
        fees = defaultdict(Decimal)
        for item in events:
            for asset, quantity in item["known_fees"].items():
                fees[asset] += quantity
        return {
            "orders": len(events),
            "accepted_orders": sum(not item["rejected"] for item in events),
            "rejected_orders": sum(item["rejected"] for item in events),
            "immediate_match_rejections": sum(item["immediate_match"] for item in events),
            "partial_orders": sum(item["partial"] for item in events),
            "filled_units": sum((item["filled_units"] for item in events), ZERO),
            "fills": sum(item["fill_count"] for item in events),
            "fee_unknown_fills": sum(item["fee_unknown_fills"] for item in events),
            "known_fees": dict(fees),
        }

    bursts = []

    def close_group(events, side, limit, quantity):
        rejected = sum(item["immediate_match"] for item in events)
        if rejected >= 2:
            bursts.append(
                {
                    "side": side,
                    "price": limit,
                    "quantity": quantity,
                    "first_at": events[0]["at"],
                    "last_at": events[-1]["at"],
                    "repeated_rejections": rejected - 1,
                    **summary(events),
                }
            )

    for (side, limit, quantity), attempts in sorted(by_key.items()):
        group = []
        for item in sorted(attempts, key=lambda row: row["at"]):
            if group and item["at"] - group[-1]["at"] > gap:
                close_group(group, side, limit, quantity)
                group = []
            group.append(item)
        close_group(group, side, limit, quantity)
    return report_value(
        {
            "schema": "qbt.rx.grid.diagnostics.v1",
            "symbol": PAIR,
            "burst_seconds": data["burst_seconds"],
            "attribution": "unassigned",
            "summary": summary([item for group in by_key.values() for item in group]),
            "bursts": bursts,
        }
    )


@dataclass(frozen=True)
class Policy:
    basis: str
    source: str
    frozen: datetime
    training_end: datetime
    lower: Decimal
    upper: Decimal
    spacing: Decimal
    tick: Decimal
    quantity: Decimal
    initial_fraction: Decimal
    latency: timedelta
    backoff: timedelta
    quote_age: timedelta
    retry_budget: int
    circuit_breaker: int
    bar_half_spread: Decimal

    @property
    def levels(self):
        count = int((self.upper - self.lower) / self.spacing)
        return tuple(self.lower + self.spacing * index for index in range(count + 1))


def read_policy(raw):
    data = fields(
        raw,
        "schema basis source frozen_at training_end lower upper spacing tick quantity initial_inventory_fraction "
        "latency_seconds backoff_seconds quote_age_seconds retry_budget circuit_breaker bar_half_spread",
    )
    check(data["schema"] == "qbt.rx.grid.policy.v1", "unknown grid policy schema")
    check(data["basis"] in ("verified_settings", "training_proxy"), "invalid grid provenance")
    policy = Policy(
        data["basis"],
        label(data["source"]),
        utc(data["frozen_at"]),
        utc(data["training_end"]),
        price(data["lower"]),
        price(data["upper"]),
        price(data["spacing"]),
        price(data["tick"]),
        price(data["quantity"]),
        amount(data["initial_inventory_fraction"]),
        timedelta(seconds=integer(data["latency_seconds"], 1, 86_400)),
        timedelta(seconds=integer(data["backoff_seconds"], 1, 86_400)),
        timedelta(seconds=integer(data["quote_age_seconds"], 1, 3600)),
        integer(data["retry_budget"], 0, 20),
        integer(data["circuit_breaker"], 1, 1000),
        price(data["bar_half_spread"]),
    )
    check(
        policy.training_end <= policy.frozen
        and policy.initial_fraction <= ONE
        and policy.lower < policy.upper
        and (policy.upper - policy.lower) % policy.spacing == ZERO
        and (policy.upper - policy.lower) / policy.spacing <= 200
        and all(value % policy.tick == ZERO for value in (policy.lower, policy.spacing)),
        "invalid frozen grid parameters",
    )
    return policy


@dataclass(frozen=True)
class Quote:
    at: datetime
    observed: datetime
    bid: Decimal
    ask: Decimal

    @property
    def mid(self):
        return (self.bid + self.ask) / 2


@dataclass(frozen=True)
class Trade:
    at: datetime
    aggressor: str
    price: Decimal
    quantity: Decimal


@dataclass(frozen=True)
class Bar:
    start: datetime
    end: datetime
    opening: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    capacity: Decimal


@dataclass(frozen=True)
class Feed:
    kind: str
    reliability: str
    venue: str
    source: str
    listed: datetime
    delisted: datetime | None
    data: tuple[Quote | Trade | Bar, ...]

    def listed_at(self, at):
        return self.listed <= at and (self.delisted is None or at < self.delisted)


def read_feed(raw):
    data = fields(raw, "schema kind reliability venue source listed_at delisted_at rows")
    kind = data["kind"]
    check(data["schema"] == "qbt.rx.grid.feed.v1" and kind in ("trades", "bars"), "unknown grid feed")
    check(data["reliability"] in ("venue", "proxy"), "invalid feed provenance")
    listed = utc(data["listed_at"])
    delisted = utc(data["delisted_at"]) if data["delisted_at"] is not None else None
    check(delisted is None or listed < delisted, "invalid listing boundary")
    events = []
    last = listed
    for raw_row in rows(data["rows"]):
        if kind == "bars":
            row = fields(raw_row, "start end open high low close max_fill_units")
            start, end = utc(row["start"]), utc(row["end"])
            opening, high, low, close = (price(row[key]) for key in ("open", "high", "low", "close"))
            check(last <= start < end and low <= min(opening, close) <= max(opening, close) <= high, "invalid grid bar")
            event = Bar(start, end, opening, high, low, close, amount(row["max_fill_units"]))
            at = end
        elif isinstance(raw_row, dict) and raw_row.get("type") == "quote":
            row = fields(raw_row, "type at observed_at bid ask")
            at, observed = utc(row["at"]), utc(row["observed_at"])
            bid, ask = price(row["bid"]), price(row["ask"])
            check(last <= at and listed <= observed <= at and bid < ask, "invalid grid quote")
            event = Quote(at, observed, bid, ask)
        else:
            row = fields(raw_row, "type at aggressor price quantity")
            at = utc(row["at"])
            check(last <= at and row["type"] == "trade" and row["aggressor"] in SIDES, "invalid grid trade")
            event = Trade(at, row["aggressor"], price(row["price"]), price(row["quantity"]))
        check(delisted is None or at < delisted, "observation outside listing")
        events.append(event)
        last = at
    check(events, "empty grid feed")
    return Feed(kind, data["reliability"], label(data["venue"]), label(data["source"]), listed, delisted, tuple(events))


@dataclass
class Order:
    slot: Decimal
    side: str
    price: Decimal
    remaining: Decimal
    attempt: int
    ready: datetime
    accepted: datetime | None = None
    sequence: int = 0


class Account:
    def __init__(self, schedule, scale):
        self.schedule = schedule
        self.maker = schedule.maker * scale
        self.taker = schedule.taker * scale
        self.slippage = schedule.slippage * scale
        self.cash = ZERO
        self.units = ZERO
        self.funding = ZERO
        self.lots = deque()
        self.realized_spread = ZERO
        self.realized_inventory = ZERO
        self.fee_eur = ZERO
        self.slippage_eur = ZERO
        self.fees = defaultdict(Decimal)
        self.ledger = []
        self.unavailable = None

    def fund(self, at, net):
        if self.cash + net < ZERO:
            self.unavailable = "unfunded_withdrawal"
            return
        self.cash += net
        self.funding += net
        self.ledger.append({"at": at, "type": "funding", "eur": net})

    def fee(self, quantity, execution, basis, rate):
        is_base = self.schedule.fee_currency == "base"
        fee = quantity * rate * (ONE if is_base else execution)
        self.fees["SUI" if is_base else "EUR"] += fee
        self.fee_eur += fee * basis if is_base else fee
        return (fee, ZERO) if is_base else (ZERO, fee)

    def cost(self, side, quantity, limit):
        if side == "buy":
            return quantity * limit * (ONE + self.maker if self.schedule.fee_currency == "quote" else ONE)
        return quantity * (ONE + self.maker if self.schedule.fee_currency == "base" else ONE)

    def fill(self, at, side, quantity, execution, basis, liquidity, **metadata):
        base_fee, quote_fee = self.fee(quantity, execution, basis, self.maker if liquidity == "maker" else self.taker)
        cash = quantity * execution
        if side == "buy":
            net = quantity - base_fee
            self.cash -= cash + quote_fee
            self.units += net
            self.lots.append([net, basis, liquidity])
            self.slippage_eur += quantity * (execution - basis)
        else:
            debit = quantity + base_fee
            self.units -= debit
            self.cash += cash - quote_fee
            while debit:
                lot = self.lots[0]
                consumed = min(lot[0], debit)
                gain = consumed * (basis - lot[1])
                if lot[2] == "maker":
                    self.realized_spread += gain
                else:
                    self.realized_inventory += gain
                lot[0] -= consumed
                debit -= consumed
                if not lot[0]:
                    self.lots.popleft()
        check(self.cash >= ZERO and self.units >= ZERO, "grid accounting overdraw")
        self.ledger.append(
            {
                "at": at,
                "type": "fill",
                "side": side,
                "quantity": quantity,
                "price": execution,
                "liquidity": liquidity,
                "fee_sui": base_fee,
                "fee_eur": quote_fee,
                "cash_eur": self.cash,
                "units": self.units,
                **metadata,
            }
        )

    def market_buy(self, quote, budget):
        execution = quote.ask * (ONE + self.slippage)
        unit_cost = execution * (ONE + self.taker if self.schedule.fee_currency == "quote" else ONE)
        step = self.schedule.step
        quantity = (budget // (unit_cost * step)) * step
        if not quantity or quantity * quote.ask < self.schedule.minimum:
            return False
        self.fill(quote.at, "buy", quantity, execution, quote.ask, "taker")
        return True

    def result(self, mark):
        if self.units and mark is None:
            self.unavailable = self.unavailable or "missing_terminal_mark"
        wealth = None if self.unavailable else self.cash + self.units * (mark or ZERO)
        unrealized = (
            None
            if self.units and mark is None
            else sum((quantity * (mark - basis) for quantity, basis, _ in self.lots), ZERO)
        )
        return {
            "status": self.unavailable or "ok",
            "funding_eur": self.funding,
            "marked_eur": wealth,
            "net_pnl_eur": None if wealth is None else wealth - self.funding,
            "idle_cash_eur": self.cash,
            "sui_units": self.units,
            "realized_spread_eur": self.realized_spread,
            "realized_inventory_pnl_eur": self.realized_inventory,
            "unrealized_inventory_pnl_eur": unrealized,
            "fees": dict(self.fees),
            "fee_cost_eur": self.fee_eur,
            "slippage_cost_eur": self.slippage_eur,
            "ledger": self.ledger,
        }


class Grid:
    def __init__(self, account, policy):
        self.account = account
        self.policy = policy
        self.orders = {}
        self.retries = {}
        self.disabled = set()
        self.sequence = 0
        self.rejects = 0
        self.stopped = None
        self.initialized = False
        self.initial_buy = None

    def free(self, side):
        balance = self.account.cash if side == "buy" else self.account.units
        reserve = sum(
            (
                self.account.cost(side, order.remaining, order.price)
                for order in self.orders.values()
                if order.side == side
            ),
            ZERO,
        )
        return balance - reserve

    def event(self, at, kind, order=None, **data):
        if order is not None:
            data.update(
                slot=order.slot, side=order.side, price=order.price, attempt=order.attempt, remaining=order.remaining
            )
        self.account.ledger.append({"at": at, "type": kind, **data})

    def cancel(self, at, reason):
        for order in self.orders.values():
            self.event(at, "cancel", order, reason=reason)
        self.orders.clear()
        self.retries.clear()
        self.initial_buy = None

    def stop(self, at, reason):
        if self.stopped is None:
            self.stopped = reason
            self.cancel(at, reason)
            self.event(at, "stop", reason=reason)

    def fund(self, at, amount):
        if amount < ZERO and self.free("buy") + amount < ZERO:
            self.cancel(at, "withdrawal")
        self.account.fund(at, amount)

    def submit(self, quote, slot, side, limit, attempt):
        limit = round_limit(limit, side, self.policy.tick)
        quantity = steps(self.policy.quantity, self.account.schedule.step)
        if limit <= ZERO or not quantity or quantity * limit < self.account.schedule.minimum:
            return
        order = Order(slot, side, limit, quantity, attempt, quote.at + self.policy.latency)
        if self.free(side) < self.account.cost(side, quantity, limit):
            self.event(
                quote.at, "skip", order, reason="insufficient_cash" if side == "buy" else "insufficient_inventory"
            )
            return
        self.orders[slot] = order
        self.event(quote.at, "submit", order)

    def reject(self, quote, order):
        del self.orders[order.slot]
        self.event(quote.at, "reject", order, reason="immediate_match")
        self.rejects += 1
        if self.rejects >= self.policy.circuit_breaker:
            self.stop(quote.at, "rejection_circuit_breaker")
        elif order.attempt < self.policy.retry_budget:
            self.retries[order.slot] = (quote.at + self.policy.backoff, order.side, order.attempt + 1)
        else:
            self.disabled.add(order.slot)
            self.event(quote.at, "retry_exhausted", order)

    def boundary(self, at, mark):
        if not self.policy.lower <= mark <= self.policy.upper:
            self.stop(at, "outside_grid")

    def on_quote(self, quote):
        if self.stopped or self.account.unavailable:
            return
        self.boundary(quote.at, quote.mid)
        if self.stopped:
            return
        if not self.initialized and self.policy.initial_fraction == ZERO:
            self.initialized = True
        if self.initial_buy is not None and quote.observed >= self.initial_buy[0]:
            _, budget = self.initial_buy
            self.initial_buy = None
            self.initialized = self.account.market_buy(quote, min(budget, self.free("buy")))
        if not self.initialized:
            if self.initial_buy is None and self.free("buy") > ZERO:
                self.initial_buy = (quote.at + self.policy.latency, self.free("buy") * self.policy.initial_fraction)
            return
        for order in tuple(self.orders.values()):
            if order.accepted is not None or quote.observed < order.ready:
                continue
            crosses = order.price >= quote.ask if order.side == "buy" else order.price <= quote.bid
            if crosses:
                self.reject(quote, order)
                if self.stopped:
                    return
            else:
                self.rejects = 0
                self.sequence += 1
                order.accepted, order.sequence = quote.at, self.sequence
                self.event(quote.at, "accept", order)
        for slot, (ready, side, attempt) in tuple(self.retries.items()):
            if quote.at < ready or quote.observed < ready:
                continue
            limit = (
                min(slot, quote.ask - self.policy.tick) if side == "buy" else max(slot, quote.bid + self.policy.tick)
            )
            del self.retries[slot]
            self.submit(quote, slot, side, limit, attempt)
            if slot not in self.orders:
                self.disabled.add(slot)
        for level in sorted(self.policy.levels, key=lambda value: (abs(value - quote.mid), value)):
            if level in self.orders or level in self.retries or level in self.disabled or level == quote.mid:
                continue
            side = "buy" if level < quote.mid else "sell"
            if (side == "buy" and level < quote.ask) or (side == "sell" and level > quote.bid):
                self.submit(quote, level, side, level, 0)

    def on_trade(self, trade, *, through, active_by=None):
        side = "sell" if trade.aggressor == "buy" else "buy"
        active_by = trade.at if active_by is None else active_by
        orders = sorted(
            (
                order
                for order in self.orders.values()
                if order.side == side and order.accepted is not None and order.accepted < active_by
            ),
            key=lambda order: (-order.price if side == "buy" else order.price, order.sequence),
        )
        remaining = trade.quantity
        for order in orders:
            distance = order.price - trade.price if side == "buy" else trade.price - order.price
            if distance < ZERO or (through and distance == ZERO):
                break
            quantity = steps(min(remaining, order.remaining), self.account.schedule.step)
            if not quantity:
                break
            order.remaining -= quantity
            self.account.fill(
                trade.at, side, quantity, order.price, order.price, "maker", slot=order.slot, remaining=order.remaining
            )
            remaining -= quantity
            if not order.remaining:
                del self.orders[order.slot]
        return remaining


def run_scenario(window, feed, policy, schedule, scenario, mode):
    scale = Decimal(SCENARIOS[scenario]) / BPS
    grid, passive = Grid(Account(schedule, scale), policy), Account(schedule, scale)
    flow_index = 0
    mark, mark_at = None, None
    passive_buy = None
    eligible = []

    def advance(at):
        nonlocal flow_index, passive_buy
        while flow_index < len(window.flows) and window.flows[flow_index].at <= at:
            settled = window.flows[flow_index].at
            credits, debits = ZERO, ZERO
            while flow_index < len(window.flows) and window.flows[flow_index].at == settled:
                value = window.flows[flow_index].eur
                credits += max(ZERO, value)
                debits += min(ZERO, value)
                flow_index += 1
            for value in (credits, debits):
                if not value:
                    continue
                if not grid.account.unavailable:
                    grid.fund(settled, value)
                if not passive.unavailable:
                    if passive_buy and passive.cash + value < passive_buy[1]:
                        passive_buy = None
                    passive.fund(settled, value)
        if feed.delisted is not None and feed.delisted <= at:
            grid.stop(feed.delisted, "delisted")

    def quote_event(quote):
        nonlocal mark, mark_at, passive_buy
        if quote.observed < window.start or quote.at - quote.observed > policy.quote_age:
            return
        if mark_at is not None and quote.observed < mark_at:
            return
        mark, mark_at = quote.mid, quote.observed
        if schedule.reject:
            grid.boundary(quote.at, quote.mid)
            return
        eligible.append(quote.at)
        grid.on_quote(quote)
        if passive.unavailable:
            return
        if passive_buy and quote.observed >= passive_buy[0]:
            _, budget = passive_buy
            passive_buy = None
            passive.market_buy(quote, budget)
        if passive_buy is None and passive.cash > ZERO:
            passive_buy = (quote.at + policy.latency, passive.cash)

    last_bar_end = None
    for event in feed.data:
        if isinstance(event, Bar):
            if event.start > window.cutoff:
                break
            if event.start >= window.start:
                advance(event.start)
                spread = policy.bar_half_spread
                check(event.opening > spread, "bar half spread reaches zero bid")
                if last_bar_end is not None and last_bar_end < event.start:
                    grid.cancel(event.start, "bar_gap")
                quote_event(Quote(event.start, event.start, event.opening - spread, event.opening + spread))
            if not window.start <= event.end <= window.cutoff:
                continue
            advance(event.end)
            mark, mark_at = event.close, event.end
            last_bar_end = event.end
            # A bar open below or above the grid is already handled by quote_event.
            if event.start < window.start or grid.stopped or grid.account.unavailable:
                continue
            low, high = ("sell", event.low), ("buy", event.high)
            extrema = (high, low) if mode == "high_first" else (low, high)
            capacity = event.capacity
            for aggressor, extreme in extrema:
                if mode != "no_maker_fill":
                    capacity = grid.on_trade(
                        Trade(event.end, aggressor, extreme, capacity), through=True, active_by=event.start
                    )
                grid.boundary(event.end, extreme)
                if grid.stopped:
                    break
            grid.boundary(event.end, event.close)
        elif window.start <= event.at <= window.cutoff:
            advance(event.at)
            if isinstance(event, Quote):
                quote_event(event)
            elif not grid.stopped and not grid.account.unavailable:
                grid.on_trade(event, through=mode == "trade_through")
    advance(window.cutoff)
    grid.cancel(window.cutoff, "cutoff")
    if mark_at is None or window.cutoff - mark_at > policy.quote_age or not feed.listed_at(window.cutoff):
        mark, mark_at = None, None
    grid_result, passive_result = grid.account.result(mark), passive.result(mark)
    grid_wealth, passive_wealth = grid_result["marked_eur"], passive_result["marked_eur"]
    return {
        "mode": mode,
        "eligible_quotes": eligible,
        "terminal_mark": mark,
        "terminal_mark_at": mark_at,
        "prelisting_net_funding_eur": sum((flow.eur for flow in window.flows if flow.at < feed.listed), ZERO),
        "stop": grid.stopped,
        "grid": grid_result,
        "passive_sui": passive_result,
        "grid_excess_eur": None if grid_wealth is None or passive_wealth is None else grid_wealth - passive_wealth,
    }


def simulate(window: Window, feed: Feed, policy: Policy, schedule, scenario="base"):
    check(
        scenario in SCENARIOS and window.start <= window.cutoff and policy.frozen <= max(window.start, feed.listed),
        "grid policy must be frozen before replay eligibility",
    )
    check(
        (schedule.asset, schedule.quote, schedule.venue) == ("SUI", "EUR", feed.venue),
        "execution schedule does not match the grid feed",
    )
    first = max(feed.listed, window.start)
    if first <= window.cutoff and feed.listed_at(first):
        check(
            max(schedule.effective, schedule.available) <= first
            and (
                schedule.expires is None
                or window.cutoff < schedule.expires
                or (feed.delisted is not None and feed.delisted <= schedule.expires)
            ),
            "execution schedule does not cover the replay window",
        )
    check(
        ZERO < schedule.step
        and tuple(sorted(window.flows, key=lambda flow: flow.at)) == window.flows
        and all(window.start <= flow.at <= window.cutoff for flow in window.flows),
        "invalid grid window",
    )
    modes = (
        ("trade_through", "trade_at_limit") if feed.kind == "trades" else ("no_maker_fill", "low_first", "high_first")
    )
    with localcontext() as context:
        context.prec = 100
        results = [run_scenario(window, feed, policy, schedule, scenario, mode) for mode in modes]
    values = [row["grid"]["marked_eur"] for row in results]
    return report_value(
        {
            "schema": "qbt.rx.grid.report.v1",
            "symbol": PAIR,
            "settings_status": policy.basis,
            "simulation_status": "proxy",
            "feed_status": feed.reliability,
            "feed_source": feed.source,
            "settings_source": policy.source,
            "frozen_at": policy.frozen,
            "training_end": policy.training_end,
            "window": {"start": window.start, "cutoff": window.cutoff},
            "venue": feed.venue,
            "cost_scenario": scenario,
            "schedule_version": schedule.version,
            "schedule_basis": schedule.basis,
            "maker_assumption": "reported_trade_volume" if feed.kind == "trades" else "strict_cross_with_bar_capacity",
            "recenter": "none",
            "shutdown_inventory": "retained",
            "scenarios": results,
            "scenario_wealth_range_eur": None if None in values else [min(values), max(values)],
        }
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    diagnostics = commands.add_parser("diagnose")
    diagnostics.add_argument("--orders", type=Path, required=True)
    replay = commands.add_parser("simulate")
    for option in ("policy", "feed", "schedule", "funding"):
        replay.add_argument("--" + option, type=Path, required=True)
    replay.add_argument("--funding-market", type=Path)
    replay.add_argument("--expected-policy-sha256")
    replay.add_argument("--scenario", choices=SCENARIOS, default="base")
    for command in (diagnostics, replay):
        command.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    fingerprints = {}

    def read(name, expected=None):
        data = getattr(args, name).read_bytes()
        verify_digest(data, expected)
        fingerprints[name] = hash_bytes(data)
        return load_json(data.decode("utf-8"))

    try:
        if args.command == "diagnose":
            result = observed_orders(read("orders"))
        else:
            policy = read_policy(read("policy", args.expected_policy_sha256))
            feed = read_feed(read("feed"))
            schedule = read_schedule(read("schedule"))
            funding = fields(read("funding"), "schema earliest_event balance_metadata flows")
            check(funding["schema"] == "qbt.rx.grid.funding.v1", "unknown funding schema")
            market = MarketData.load(args.funding_market) if args.funding_market is not None else None
            if market is not None:
                fingerprints["funding_market"] = market.fingerprint
            window = prepare(
                rows(funding["flows"]),
                earliest_event=funding["earliest_event"],
                balance_metadata=fields(funding["balance_metadata"], "timestamp"),
                quote=market.quote if market is not None else lambda _asset, _at: None,
            )
            result = simulate(window, feed, policy, schedule, args.scenario)
        result["sha256"] = fingerprints
        destination = args.out.resolve()
        check(not destination.is_relative_to(Path(__file__).resolve().parents[2]), "grid output must be outside repo")
        report = json_bytes(result) + b"\n"
        descriptor = os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(descriptor, "wb") as file:
            file.write(report)
    except (OSError, ValueError, ArithmeticError, TypeError, KeyError):
        parser.exit(2, "invalid grid inputs or unavailable output path\n")


if __name__ == "__main__":
    main()
