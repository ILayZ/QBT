"""Simulate the RX core policies using local funding, market data and recurring schedule evidence."""

from __future__ import annotations

import argparse
import os
from collections import defaultdict
from dataclasses import dataclass, field, replace
from datetime import datetime, time
from decimal import Decimal, localcontext
from pathlib import Path

from .lab_rx_market import SCENARIOS, Fill, MarketData, currency, fields, label, price_evidence, rows, stamp
from .lab_rx_protocol import HOUR, Flow, Window, first_open, prepare, protocol, utc
from .paper import InvalidInput, decimal_text, json_bytes, load_json
from .rx_import import amount

ZERO = Decimal(0)
SPLIT = {"BTC": Decimal("0.70"), "ETH": Decimal("0.30")}
SCHEDULE_SCHEMA = "qbt.rx.recurring-schedule.v1"
REPORT_SCHEMA = "qbt.rx.core-policies.v1"


def nullable_text(value: Decimal | None) -> str | None:
    return None if value is None else decimal_text(value)


def total(values: dict[str, Decimal]) -> Decimal:
    return sum(values.values(), ZERO)


def amounts(values: dict[str, Decimal]) -> dict[str, str]:
    return {asset: decimal_text(value) for asset, value in sorted(values.items())}


@dataclass(frozen=True)
class Leg:
    asset: str
    daily_eur: Decimal
    weekdays: frozenset[int]


@dataclass(frozen=True)
class Revision:
    effective: datetime
    known: datetime
    legs: tuple[Leg, ...]
    evidence: str

    def budgets(self, at: datetime) -> dict[str, Decimal]:
        return {leg.asset: leg.daily_eur for leg in self.legs if at.weekday() in leg.weekdays}


@dataclass(frozen=True)
class Occurrence:
    at: datetime
    asset: str
    budget: Decimal
    missed: bool
    evidence: str


@dataclass(frozen=True)
class StakingCredit:
    at: datetime
    asset: str
    rate: Decimal
    evidence: str


@dataclass(frozen=True)
class RecurringSchedule:
    revisions: tuple[Revision, ...]
    history: tuple[Occurrence, ...]

    @classmethod
    def read(cls, value: object) -> RecurringSchedule:
        data = fields(value, "schema revisions history")
        if data["schema"] != SCHEDULE_SCHEMA:
            raise InvalidInput("unknown recurring schedule schema")

        revisions = []
        for raw in rows(data["revisions"]):
            entry = fields(raw, "effective_at known_at evidence legs")
            legs = []
            for raw_leg in rows(entry["legs"]):
                leg = fields(raw_leg, "asset daily_eur weekdays")
                weekdays = rows(leg["weekdays"])
                if not weekdays or any(type(day) is not int or not 0 <= day <= 6 for day in weekdays):
                    raise InvalidInput("invalid recurring weekdays")
                legs.append(Leg(tradable(leg["asset"]), Decimal(amount(leg["daily_eur"])), frozenset(weekdays)))
            if len({leg.asset for leg in legs}) != len(legs):
                raise InvalidInput("duplicate recurring asset")
            revisions.append(
                Revision(utc(entry["effective_at"]), utc(entry["known_at"]), tuple(legs), label(entry["evidence"]))
            )
        keys = {(item.effective, item.known) for item in revisions}
        if len(keys) != len(revisions):
            raise InvalidInput("duplicate recurring schedule revision")

        history = []
        for raw in rows(data["history"]):
            entry = fields(raw, "at asset budget_eur kind status evidence")
            if entry["kind"] in ("manual", "grid"):
                continue
            if entry["kind"] != "recurring" or entry["status"] not in ("scheduled", "missed"):
                raise InvalidInput("invalid historical recurrence")
            history.append(
                Occurrence(
                    utc(entry["at"]),
                    tradable(entry["asset"]),
                    Decimal(amount(entry["budget_eur"])),
                    entry["status"] == "missed",
                    label(entry["evidence"]),
                )
            )
        if len({(item.at, item.asset) for item in history}) != len(history):
            raise InvalidInput("duplicate historical recurrence")
        return cls(
            tuple(sorted(revisions, key=lambda item: (item.effective, item.known))),
            tuple(sorted(history, key=lambda item: (item.at, item.asset))),
        )

    def at(self, decision: datetime) -> Revision | None:
        return next(
            (item for item in reversed(self.revisions) if max(item.effective, item.known) <= decision),
            None,
        )


def tradable(value: object) -> str:
    asset = currency(value)
    if asset == "EUR":
        raise InvalidInput("EUR cannot be a recurring investment leg")
    return asset


def read_staking(value: object) -> tuple[StakingCredit, ...]:
    data = fields(value, "schema credits")
    if data["schema"] != "qbt.rx.staking-sensitivity.v1":
        raise InvalidInput("unknown staking sensitivity schema")
    credits = []
    for raw in rows(data["credits"]):
        entry = fields(raw, "at asset rate evidence")
        rate = Decimal(amount(entry["rate"]))
        if rate > 1:
            raise InvalidInput("staking credit exceeds pre-credit units")
        credits.append(StakingCredit(utc(entry["at"]), tradable(entry["asset"]), rate, label(entry["evidence"])))
    if not credits or len({(credit.at, credit.asset) for credit in credits}) != len(credits):
        raise InvalidInput("staking sensitivity requires unique evidence-backed credits")
    return tuple(sorted(credits, key=lambda credit: (credit.at, credit.asset)))


@dataclass(frozen=True)
class Order:
    decision: datetime
    asset: str
    budget: Decimal
    allocation: str
    direct_eur: bool = False
    sell_units: Decimal = ZERO
    buy_asset: str | None = None

    @property
    def at(self) -> datetime:
        return first_open(self.decision)


@dataclass
class Portfolio:
    market: MarketData
    scenario: str
    cash: Decimal = ZERO
    positions: dict[str, Decimal] = field(default_factory=lambda: defaultdict(Decimal))
    sleeve: dict[str, Decimal] = field(default_factory=lambda: defaultdict(Decimal))
    earmarks: dict[str, Decimal] = field(default_factory=lambda: defaultdict(Decimal))
    reserved: Decimal = ZERO
    fees: dict[str, Decimal] = field(default_factory=lambda: defaultdict(Decimal))
    fx_cost: Decimal = ZERO
    trades: list[dict] = field(default_factory=list)
    opportunities: list[dict] = field(default_factory=list)
    flows: list[dict] = field(default_factory=list)
    rewards: list[dict] = field(default_factory=list)
    reasons: set[str] = field(default_factory=set)

    def settle(self, at: datetime, flows: list[Flow], funding_mode: str, *, split: bool) -> None:
        if not flows:
            return
        before = self.nav(at)
        for flow in sorted(flows, key=lambda flow: flow.native < 0):
            if funding_mode == "common-in-kind" and flow.currency != "EUR":
                if self.sleeve[flow.currency] + flow.native < 0:
                    self.reasons.add("unfunded_native_withdrawal")
                    break
                self.sleeve[flow.currency] += flow.native
            else:
                free = self.cash - self.reserved
                if free + flow.eur < 0:
                    self.reasons.add("unfunded_eur_withdrawal")
                    break
                self.cash += flow.eur
                if not split:
                    continue
                if flow.eur > 0:
                    for asset, weight in SPLIT.items():
                        self.earmarks[asset] += flow.eur * weight
                else:
                    # Use free unallocated cash first, then reduce split envelopes proportionally.
                    earmarked = total(self.earmarks)
                    reduction = max(ZERO, earmarked - (self.cash - self.reserved))
                    if reduction and earmarked:
                        btc = reduction * self.earmarks["BTC"] / earmarked
                        self.earmarks["BTC"] -= btc
                        self.earmarks["ETH"] -= reduction - btc
        self.flows.append({"at": stamp(at), "pre_flow_nav_eur": nullable_text(before)})

    def nav(self, at: datetime) -> Decimal | None:
        result = self.cash
        missing = False
        for balances in (self.positions, self.sleeve):
            for asset, quantity in balances.items():
                if quantity:
                    mark = self.market.mark(asset, at)
                    if mark is None:
                        self.reasons.add(f"missing_mark:{asset}")
                        missing = True
                    else:
                        result += quantity * mark.eur_mid
        return None if missing else result

    def record(self, order: Order, fill: Fill, side: str) -> None:
        self.trades.append(
            {
                "asset": order.asset,
                "side": side,
                "decision_at": stamp(order.decision),
                "execution_at": stamp(order.at),
                "status": fill.status,
                "budget_eur": decimal_text(order.budget),
                "gross_units": decimal_text(fill.gross_units),
                "net_units": decimal_text(fill.net_units),
                "cash_eur": decimal_text(fill.eur),
                "fee": decimal_text(fill.fee),
                "fee_currency": fill.fee_currency,
                "fx_cost_eur": decimal_text(fill.fx_cost_eur),
                "price": price_evidence(fill.price),
                "execution_schedule": fill.schedule.version if fill.schedule else None,
            }
        )
        if fill.status == "unknown_cost":
            self.reasons.add(f"unknown_execution_cost:{order.asset}")
        if fill.fee_currency and fill.fee:
            self.fees[fill.fee_currency] += fill.fee
        self.fx_cost += fill.fx_cost_eur

    def execute(self, order: Order) -> None:
        self.reserved -= order.budget
        if order.sell_units:
            fill = self.market.trade(order.asset, order.at, order.sell_units, side="sell", scenario=self.scenario)
            self.record(order, fill, "sell")
            self.positions[order.asset] -= fill.net_units
            self.cash += fill.eur
            if fill.status == "filled" and order.buy_asset is not None:
                self.buy(Order(order.decision, order.buy_asset, fill.eur, "rebalance"))
            return
        unspent = self.buy(order)
        if order.allocation == "split":
            self.earmarks[order.asset] += unspent

    def buy(self, order: Order) -> Decimal:
        fill = self.market.trade(
            order.asset, order.at, order.budget, scenario=self.scenario, direct_eur=order.direct_eur
        )
        if fill.eur > order.budget or fill.eur > self.cash - self.reserved:
            raise ArithmeticError("execution exceeds reserved funding")
        self.record(order, fill, "buy")
        self.cash -= fill.eur
        self.positions[order.asset] += fill.net_units
        return order.budget - fill.eur

    def allocate(
        self,
        at: datetime,
        budgets: dict[str, Decimal],
        allocation: str,
        *,
        cutoff: datetime,
        missed: frozenset[str] = frozenset(),
        evidence: str | None = None,
    ) -> list[Order]:
        eligible = {asset: budget for asset, budget in budgets.items() if asset not in missed}
        planned = total(eligible)
        free = self.cash - self.reserved
        available = min(free, planned)
        granted = ZERO
        orders = []
        assets = sorted(eligible)
        for asset, budget in sorted(budgets.items()):
            status = "reserved"
            reserved = ZERO
            if asset in missed:
                status = "historical_miss"
            elif first_open(at) > cutoff:
                status = "after_cutoff"
            elif not available:
                status = "unfunded"
            else:
                if available == planned:
                    reserved = budget
                elif asset == assets[-1]:
                    reserved = available - granted
                else:
                    reserved = budget * available / planned
                granted += reserved
                self.reserved += reserved
                if allocation == "split":
                    self.earmarks[asset] -= reserved
                direct_eur = allocation in ("matched", "basket") and asset == "BTC"
                orders.append(Order(at, asset, reserved, allocation, direct_eur))
            self.opportunities.append(
                {
                    "decision_at": stamp(at),
                    "execution_at": stamp(first_open(at)),
                    "asset": asset,
                    "planned_eur": decimal_text(budget),
                    "reserved_eur": decimal_text(reserved),
                    "status": status,
                    "evidence": evidence,
                }
            )
        return orders

    def rebalance(self, at: datetime) -> Order | None:
        if not any(self.positions.values()):
            return None
        marks = {asset: self.market.mark(asset, at) for asset in SPLIT}
        for asset, mark in marks.items():
            if mark is None:
                self.reasons.add(f"missing_rebalance_mark:{asset}")
        if any(mark is None for mark in marks.values()):
            return None
        btc_value = self.positions["BTC"] * marks["BTC"].eur_mid
        eth_value = self.positions["ETH"] * marks["ETH"].eur_mid
        excess = btc_value - (btc_value + eth_value) * SPLIT["BTC"]
        if not excess:
            return None
        sell, buy = ("BTC", "ETH") if excess > 0 else ("ETH", "BTC")
        sell_units = min(self.positions[sell], abs(excess) / marks[sell].eur_mid)
        return Order(at, sell, ZERO, "rebalance", sell_units=sell_units, buy_asset=buy)

    def result(self, cutoff: datetime, net_funding: Decimal) -> dict:
        marked = self.nav(cutoff)
        return {
            "status": "available" if not self.reasons else "unavailable",
            "reasons": sorted(self.reasons),
            "terminal_marked_eur": nullable_text(marked if not self.reasons else None),
            "net_pnl_eur": nullable_text(marked - net_funding if not self.reasons else None),
            "cash_eur": decimal_text(self.cash),
            "reserved_eur": decimal_text(self.reserved),
            "cash_drag_eur": decimal_text(self.cash),
            "earmarked_eur": amounts(self.earmarks),
            "positions": amounts(self.positions),
            "common_native_sleeve": amounts(self.sleeve),
            "fees_by_currency": amounts(self.fees),
            "fx_cost_eur": decimal_text(self.fx_cost),
            "orders": self.trades,
            "opportunities": self.opportunities,
            "funding_checkpoints": self.flows,
            "staking_credits": self.rewards,
        }


def run_policy(
    window: Window,
    market: MarketData,
    schedule: RecurringSchedule,
    policy: str,
    *,
    funding_mode: str,
    scenario: str,
    staking: tuple[StakingCredit, ...] = (),
) -> dict:
    """Replay one independent funding stream using the same settlement and execution loop."""
    state = Portfolio(market, scenario)
    funding = defaultdict(list)
    for flow in window.flows:
        funding[flow.at].append(flow)
    history = defaultdict(list)
    if policy == "current-dca-historical":
        for occurrence in schedule.history:
            if window.start <= occurrence.at <= window.cutoff:
                history[occurrence.at].append(occurrence)
    rewards = defaultdict(list)
    for credit in staking:
        if window.start <= credit.at <= window.cutoff:
            rewards[credit.at].append(credit)

    hour = window.start.replace(minute=0, second=0, microsecond=0)
    times = {window.start, window.cutoff, *funding, *history, *rewards}
    while hour <= window.cutoff:
        if hour >= window.start:
            times.add(hour)
        hour += HOUR

    spec = protocol()
    daily_clock = time(spec["clock"]["decision_hour_utc"])
    daily_cap = Decimal(spec["matched"]["daily_cap_eur"])
    split = policy in ("btc-eth-70-30", "btc-eth-70-30-monthly-rebalance")
    pending: dict[datetime, dict[tuple[str, str], Order]] = defaultdict(dict)
    for at in sorted(times):
        state.settle(at, funding.get(at, []), funding_mode, split=split)
        if state.reasons.intersection({"unfunded_eur_withdrawal", "unfunded_native_withdrawal"}):
            for group in pending.values():
                for order in group.values():
                    if order.allocation == "split":
                        state.earmarks[order.asset] += order.budget
            state.reserved = ZERO
            break
        for credit in rewards.get(at, ()):
            quantity = state.positions[credit.asset] * credit.rate
            state.positions[credit.asset] += quantity
            state.rewards.append(
                {"at": stamp(at), "asset": credit.asset, "units": decimal_text(quantity), "evidence": credit.evidence}
            )
        for order in pending.pop(at, {}).values():
            state.execute(order)

        hourly = not (at.minute or at.second or at.microsecond)
        daily = at.time() == daily_clock
        budgets = {}
        evidence = None
        missed = frozenset()
        allocation = policy
        if policy == "btc-on-receipt" and (hourly or at in funding) and state.cash - state.reserved > 0:
            budgets = {"BTC": state.cash - state.reserved}
        elif split and (hourly or at in funding):
            allocation = "split"
            budgets = {asset: budget for asset, budget in state.earmarks.items() if budget > 0}
            if policy.endswith("monthly-rebalance") and daily and at.day == 1 and first_open(at) <= window.cutoff:
                order = state.rebalance(at)
                if order:
                    pending[order.at][(order.allocation, order.asset)] = order
        elif policy == "daily-btc" and daily:
            budgets = {"BTC": daily_cap}
        elif policy in ("current-dca", "matched-current-dca", "matched-btc-dca") and daily:
            revision = schedule.at(at)
            if revision is not None:
                budgets = revision.budgets(at)
                evidence = revision.evidence
            if policy == "matched-btc-dca" and budgets:
                budgets = {"BTC": total(budgets)}
            if policy == "matched-btc-dca":
                allocation = "matched"
            elif policy == "matched-current-dca":
                allocation = "basket"
        elif at in history:
            budgets = {item.asset: item.budget for item in history[at]}
            missed = frozenset(item.asset for item in history[at] if item.missed)

        for order in state.allocate(at, budgets, allocation, cutoff=window.cutoff, missed=missed, evidence=evidence):
            key = order.allocation, order.asset
            previous = pending[order.at].get(key)
            if previous is not None:
                order = replace(order, budget=order.budget + previous.budget)
            pending[order.at][key] = order
        if at in history:
            for opportunity, occurrence in zip(state.opportunities[-len(history[at]) :], history[at], strict=True):
                opportunity["evidence"] = occurrence.evidence

    if policy in ("current-dca", "matched-current-dca", "matched-btc-dca") and schedule.at(window.cutoff) is None:
        state.reasons.add("missing_causal_schedule")
    if policy == "current-dca-historical" and not history:
        state.reasons.add("missing_historical_schedule")
    net_funding = sum((flow.eur for flow in window.flows), ZERO)
    return state.result(window.cutoff, net_funding)


def matched_comparison(basket: dict, btc: dict, market: MarketData) -> dict:
    """Require the same funded opportunities and observable direct BTC/EUR opens."""

    def grouped(result: dict) -> dict[datetime, tuple[Decimal, Decimal, str]]:
        groups = {}
        for op in result["opportunities"]:
            at = utc(op["execution_at"])
            planned, reserved, status = groups.get(at, (ZERO, ZERO, op["status"]))
            groups[at] = (planned + Decimal(op["planned_eur"]), reserved + Decimal(op["reserved_eur"]), status)
        return groups

    basket_groups, btc_groups = grouped(basket), grouped(btc)
    reasons = set()
    if basket_groups != btc_groups:
        reasons.add("divergent_funded_schedule")
    if basket["status"] != "available" or btc["status"] != "available":
        reasons.add("unavailable_policy")
    if any(order["status"] in ("no_open", "venue_reject", "unknown_cost") for order in basket["orders"]):
        reasons.add("unavailable_basket_execution")
    if not any(reserved for _, reserved, _ in btc_groups.values()):
        reasons.add("no_funded_opportunity")
    opportunities = []
    for at, (planned, reserved, status) in btc_groups.items():
        opening = market.opening("BTC", at, direct_eur=True) if reserved else None
        if reserved and opening is None:
            reasons.add("missing_direct_btc_eur_open")
        if opening is not None:
            schedule = market.schedule(opening)
            if schedule is None or schedule.reject:
                reasons.add("unavailable_direct_btc_eur_execution")
        opportunities.append(
            {
                "execution_at": stamp(at),
                "planned_eur": decimal_text(planned),
                "btc_reserved_eur": decimal_text(reserved),
                "basket_reserved_eur": decimal_text(basket_groups.get(at, (ZERO, ZERO, ""))[1]),
                "status": status,
                "direct_btc_eur_open": price_evidence(opening),
            }
        )
    return {
        "status": "comparable" if not reasons else "unavailable",
        "reasons": sorted(reasons),
        "opportunities": opportunities,
        "basket_minus_btc_eur": (
            decimal_text(Decimal(basket["terminal_marked_eur"]) - Decimal(btc["terminal_marked_eur"]))
            if not reasons
            else None
        ),
    }


def simulate(
    window: Window,
    market: MarketData,
    schedule: RecurringSchedule,
    *,
    funding_mode: str = "eur-equivalent",
    scenario: str = "base",
    staking: tuple[StakingCredit, ...] = (),
) -> dict:
    """Produce baseline results plus explicitly labeled, opt-in staking sensitivity."""
    if funding_mode not in protocol()["funding_modes"] or scenario not in SCENARIOS:
        raise InvalidInput("unsupported funding mode or cost scenario")
    policies = (
        "cash",
        "btc-on-receipt",
        "daily-btc",
        "btc-eth-70-30",
        "btc-eth-70-30-monthly-rebalance",
        "current-dca",
        "current-dca-historical",
        "matched-current-dca",
        "matched-btc-dca",
    )
    with localcontext() as context:
        context.prec = 200
        baseline = {
            policy: run_policy(window, market, schedule, policy, funding_mode=funding_mode, scenario=scenario)
            for policy in policies
        }
        sensitivity = (
            run_policy(
                window, market, schedule, "current-dca", funding_mode=funding_mode, scenario=scenario, staking=staking
            )
            if staking
            else None
        )
        return {
            "schema": REPORT_SCHEMA,
            "protocol": protocol()["version"],
            "funding_mode": funding_mode,
            "scenario": scenario,
            "market_sha256": market.fingerprint,
            "start": stamp(window.start),
            "cutoff": stamp(window.cutoff),
            "net_funding_eur": decimal_text(sum((flow.eur for flow in window.flows), ZERO)),
            "staking": "off",
            "policies": baseline,
            "matched": matched_comparison(baseline["matched-current-dca"], baseline["matched-btc-dca"], market),
            "current_dca_staking_sensitivity": sensitivity,
        }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("funding", "market", "schedule", "out"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--staking", type=Path)
    parser.add_argument("--expected-market-sha256")
    parser.add_argument("--funding-mode", choices=protocol()["funding_modes"], default="eur-equivalent")
    parser.add_argument("--scenario", choices=SCENARIOS, default="base")
    args = parser.parse_args()
    try:
        paths = {name: getattr(args, name).resolve() for name in ("funding", "market", "schedule", "out")}
        if args.staking is not None:
            paths["staking"] = args.staking.resolve()
        root = Path(__file__).resolve().parents[2]
        if any(path.is_relative_to(root) for path in paths.values()):
            raise InvalidInput("use private paths outside checkout")
        market = MarketData.load(paths["market"], expected_sha256=args.expected_market_sha256)
        funding = fields(load_json(paths["funding"].read_text(encoding="utf-8")), "earliest_event cutoff flows")
        window = prepare(
            rows(funding["flows"]),
            earliest_event=funding["earliest_event"],
            balance_metadata={"timestamp": funding["cutoff"]},
            quote=market.quote,
        )
        schedule = RecurringSchedule.read(load_json(paths["schedule"].read_text(encoding="utf-8")))
        staking = read_staking(load_json(paths["staking"].read_text(encoding="utf-8"))) if "staking" in paths else ()
        report = simulate(
            window, market, schedule, funding_mode=args.funding_mode, scenario=args.scenario, staking=staking
        )
        with open(paths["out"], "xb", opener=lambda path, flags: os.open(path, flags, 0o600)) as output:
            output.write(json_bytes(report) + b"\n")
    except (OSError, KeyError, TypeError, ValueError, ArithmeticError, AttributeError, RecursionError):
        parser.exit(2, "RX core policies failed: invalid fixture or inaccessible output\n")


if __name__ == "__main__":
    main()
