"""Reconstruct observed RX balances and EUR NAV from local settled evidence."""

from __future__ import annotations

import argparse
import os
from collections import defaultdict
from datetime import timedelta
from decimal import Decimal, Inexact, localcontext
from pathlib import Path

from .lab_rx_market import MarketData
from .lab_rx_protocol import protocol, utc
from .paper import decimal_text, json_bytes, load_json
from .rx_import import amount, currency, normalize, require

ZERO = Decimal(0)
BUCKETS = ("available", "reserved", "staked")
FEE_MODES = ("included", "separate", "unknown", "none")


def units(value):
    # The importer validates 24 integer and 24 fractional digits.
    return Decimal(amount(value))


def text(value):
    return None if value is None else decimal_text(value)


def total(values):
    values = tuple(values)
    return None if None in values else sum(values, ZERO)


def iso(at):
    return at.isoformat().replace("+00:00", "Z")


def event_key(row):
    return row["account"], row["id"]


def unique_index(rows, key):
    index = {key(row): row for row in rows}
    require(len(index) == len(rows), "duplicate evidence")
    return index


def valued(values, market, at):
    marks = []
    for asset, quantity in values.items():
        if not quantity:
            continue
        quote = market.quote(asset, at)
        marks.append(None if quote is None else quantity * quote[0])
    return total(marks)


class Balances:
    def __init__(self):
        self.by_asset = defaultdict(lambda: dict.fromkeys(BUCKETS, ZERO))
        self.overdrawn = set()

    def move(self, asset, quantity, bucket="available"):
        require(bucket in BUCKETS, "unknown balance bucket")
        self.by_asset[asset][bucket] += quantity
        if self.by_asset[asset][bucket] < 0:
            self.overdrawn.add((asset, bucket))

    def transfer(self, asset, quantity, source, destination):
        self.move(asset, -quantity, source)
        self.move(asset, quantity, destination)

    def totals(self):
        return {asset: sum(buckets.values(), ZERO) for asset, buckets in self.by_asset.items()}


def venue_leg(leg):
    return leg is not None and leg["account"] == "revolut_x"


def staking_leg(row):
    source, dest = row["source"], row["destination"]
    if source and dest:
        require((source["currency"], source["amount"]) == (dest["currency"], dest["amount"]),
                "staking transfer legs disagree")
    return source or dest


def fees(row, annotation, balances, market, at):
    known, unknown = [], False
    for name in ("source", "destination"):
        leg = row[name]
        mode = annotation.get(name + "_fee", "unknown" if leg and "fee" in leg else "none")
        require(mode in FEE_MODES, "invalid fee treatment")
        if mode == "none":
            require(leg is None or not Decimal(leg.get("fee", "0")), "fee evidence may not be discarded")
        elif mode == "unknown":
            unknown = True
        else:
            require(leg is not None and "fee" in leg, "missing fee amount")
            asset, quantity = leg["fee_currency"], Decimal(leg["fee"])
            if mode == "separate":
                require(venue_leg(leg), "separate fee must debit the observed account")
                balances.move(asset, -quantity)
            known.append({"asset": asset, "amount": text(quantity), "treatment": mode,
                          "eur": text(valued({asset: quantity}, market, at))})
    if row["type"] in ("buy", "sell") and not known:
        unknown |= not all(annotation.get(name + "_fee") == "none" for name in ("source", "destination"))
    return known, unknown


def apply_event(row, annotation, state, market, at, bridge, delayed):
    kind, category = row["type"], row["classification"]
    src, dst = row["source"], row["destination"]
    before = valued(state.totals(), market, at)
    flow = ZERO
    if category in ("deposit", "withdrawal"):
        sign = 1 if category == "deposit" else -1
        flow = valued({src["currency"]: sign * Decimal(src["amount"])}, market, at)
    debit_bucket = annotation.get("debit_bucket", "available")
    if category == "internal":
        pass
    elif kind in ("stake", "un_stake"):
        leg = staking_leg(row)
        asset, quantity = leg["currency"], Decimal(leg["amount"])
        if kind == "stake":
            state.transfer(asset, quantity, "available", "staked")
        else:
            unlock = utc(annotation.get("unlock_at", iso(at)))
            require(unlock >= at, "unlock precedes unstake")
            state.transfer(asset, quantity, "staked", "available" if unlock == at else "reserved")
            if unlock > at:
                delayed[unlock].append((asset, quantity))
    else:
        if venue_leg(src):
            state.move(src["currency"], -Decimal(src["amount"]), debit_bucket)
        if venue_leg(dst):
            state.move(dst["currency"], Decimal(dst["amount"]))
    fee_rows, unknown = fees(row, annotation, state, market, at)
    # The bridge shows costs once even when they are embedded in observed units.
    costs = total(-Decimal(fee["eur"]) if fee["eur"] is not None else None for fee in fee_rows)
    after = valued(state.totals(), market, at)
    change_ex_cost = total((after, -before if before is not None else None,
                            -flow if flow is not None else None, -costs if costs is not None else None))
    bridge["external_flows"].append(flow)
    bridge["costs"].append(costs)
    bridge["rewards" if kind == "reward" else "trade_settlement"].append(change_ex_cost)
    return before, after, flow, fee_rows, unknown, costs, change_ex_cost


def execution_diagnostics(orders, events, annotations, market):
    linked = defaultdict(list)
    for row in events:
        if row["order_id"] is not None and row["type"] in ("buy", "sell"):
            linked[row["order_id"]].append(row)
    report = []
    seen_fills = set()
    absolute_residuals = []
    for order_id, order in orders.items():
        status, side = order["status"], order["side"]
        require(status in ("open", "filled", "cancelled", "rejected") and side in ("buy", "sell"),
                "invalid observed order")
        base, quote = currency(order["base"]), currency(order["quote"])
        require(base != quote, "invalid observed pair")
        quantity = units(order["quantity"])
        filled = ZERO
        per_movement = defaultdict(lambda: [ZERO, ZERO])
        movements = {event_key(row): row for row in linked.pop(order_id, ())}
        for fill in order["fills"]:
            key = event_key(fill["movement"])
            require(fill["id"] not in seen_fills and key in movements and status != "rejected",
                    "fill has no settled movement")
            seen_fills.add(fill["id"])
            row = movements[key]
            require(utc(row["created"]) <= utc(fill["at"]) <= utc(row["settled"]), "fill outside movement times")
            base_units, quote_units = units(fill["base_units"]), units(fill["quote_units"])
            require(base_units > 0 and quote_units > 0, "empty observed fill")
            per_movement[key][0] += base_units
            per_movement[key][1] += quote_units
            filled += base_units
        require(filled <= quantity and (status != "filled" or filled == quantity)
                and (status != "rejected" or not movements), "inconsistent order totals")
        residuals = []
        for key, row in movements.items():
            src, dst = row["source"], row["destination"]
            require(row["type"] == side and (src["currency"], dst["currency"]) ==
                    ((quote, base) if side == "buy" else (base, quote)), "order pair differs from movement")
            if key not in per_movement:
                residuals.append({"movement": row["id"], "status": "missing_fills"})
                continue
            gross_base, gross_quote = per_movement[key]
            source_gross, destination_gross = (gross_quote, gross_base) if side == "buy" else (gross_base, gross_quote)
            residual = {"movement": row["id"]}
            for name, leg, observed, direction in (
                ("source", src, source_gross, 1), ("destination", dst, destination_gross, -1),
            ):
                included = annotations.get(key, {}).get(name + "_fee") == "included"
                if included and leg.get("fee_currency") == leg["currency"]:
                    observed += direction * Decimal(leg["fee"])
                difference = Decimal(leg["amount"]) - observed
                residual[name] = text(difference)
                absolute_residuals.append(valued({leg["currency"]: abs(difference)}, market, utc(row["settled"])))
            residual["status"] = "matched" if residual["source"] == residual["destination"] == "0" else "unexplained"
            residuals.append(residual)
        report.append({"order": order_id, "status": status, "side": side, "filled_units": text(filled),
                       "unfilled_units": text(quantity - filled), "fill_count": len(order["fills"]),
                       "fills": order["fills"], "movement_reconciliation": residuals})
    gap = total(absolute_residuals)
    return {"orders": report, "missing_order_evidence": sum(map(len, linked.values())),
            "absolute_fill_gap_eur": text(gap)}, gap


def opening_balances(flows, evidence, state):
    declared = evidence.get("opening_buckets", {})
    openings = {row["currency"]: Decimal(row["amount"]) for row in flows if row["kind"] == "opening"}
    require(declared.keys() <= openings.keys(), "opening buckets without verified inventory")
    for asset, quantity in openings.items():
        buckets = declared.get(asset, {"available": text(quantity)})
        require(buckets.keys() <= set(BUCKETS), "unknown opening bucket")
        require(sum(map(units, buckets.values()), ZERO) == quantity, "opening bucket total mismatch")
        for bucket, value in buckets.items():
            state.move(asset, units(value), bucket)


def checkpoints(start, cutoff):
    midnight = start.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
    times = {start, cutoff}
    while midnight < cutoff:
        times.add(midnight)
        midnight += timedelta(days=1)
    return times


def reconcile_snapshot(actual, evidence, market, cutoff, tolerance):
    expected = {currency(k): units(v) for k, v in evidence["balances"].items()}
    unit_tolerances = {currency(k): units(v) for k, v in evidence.get("unit_tolerances", {}).items()}
    rows, values = {}, []
    for asset in sorted(actual.keys() | expected.keys()):
        observed, reported = actual.get(asset, ZERO), expected.get(asset, ZERO)
        residual = observed - reported
        value = valued({asset: abs(residual)}, market, cutoff)
        values.append(value)
        rows[asset] = {"observed": text(observed), "snapshot": text(reported), "residual": text(residual),
                       "tolerance_units": text(unit_tolerances.get(asset, ZERO)),
                       "absolute_residual_eur": text(value),
                       "within_unit_tolerance": abs(residual) <= unit_tolerances.get(asset, ZERO)}
    eur_gap = total(values)
    verified = eur_gap is not None and eur_gap <= tolerance
    return rows, eur_gap, verified


def source_valuation(actual, evidence, market, cutoff):
    rates = {"EUR": Decimal(1)}
    for asset, mark in evidence.get("source_marks", {}).items():
        at, available = utc(mark["at"]), utc(mark["available_at"])
        require(at <= available <= cutoff and cutoff - at <= market.max_age, "noncausal or stale source mark")
        quote = currency(mark["quote"])
        require(asset != "EUR" and currency(asset) != quote, "invalid source pair")
        fx = market.quote(quote, at)
        rates[asset] = None if fx is None else units(mark["price"]) * fx[0]
        require(units(mark["price"]) > 0, "invalid source price")
    source = total(quantity * rates[asset] if rates.get(asset) is not None else None
                   for asset, quantity in actual.items() if quantity)
    common = valued(actual, market, cutoff)
    return {"source_at_causal_fx_mid": text(source), "common_eur_marks": text(common),
            "source_minus_common_eur": text(source - common if source is not None and common is not None else None)}


def replay(bundle, evidence, market):
    with localcontext() as context:
        context.prec = 256
        context.traps[Inexact] = True
        return _replay(bundle, evidence, market)


def _replay(bundle, evidence, market):
    require(evidence["schema"] == "qbt.rx.actual.evidence.v1", "unknown Actual evidence schema")
    start, cutoff = utc(bundle["start"]), utc(evidence["balance_metadata"]["timestamp"])
    spec = protocol()
    tolerance = Decimal(spec["quality"]["max_unexplained_eur"])
    require(cutoff == utc(bundle["cutoff"]) and cutoff.date().isoformat() == spec["snapshot_utc_day"],
            "snapshot and protocol cutoff differ")
    flows, rows, funding_reconciliation = normalize(bundle)
    require(not any(row["residual"] is not None and Decimal(row["residual"]) for row in funding_reconciliation),
            "funding statement differs")
    state = Balances()
    opening_balances(flows, evidence, state)
    events = [row for row in rows if row["classification"] != "excluded"]
    annotations = unique_index(evidence.get("movements", []), event_key)
    orders = unique_index(evidence.get("orders", []), lambda row: row["id"])
    require(annotations.keys() <= {event_key(row) for row in events}, "unknown settlement annotation")
    for row in events:
        annotation = annotations.get(event_key(row), {})
        require(set(annotation) <= {"account", "id", "source_fee", "destination_fee", "debit_bucket", "unlock_at"},
                "unknown settlement annotation field")
        require(annotation.get("debit_bucket", "available") in ("available", "reserved"), "invalid debit bucket")
        require("unlock_at" not in annotation or row["type"] == "un_stake", "unlock requires observed unstake")
        require(row["classification"] != "internal" or not annotation, "internal fees require a distinct movement")
    execution, fill_gap = execution_diagnostics(orders, events, annotations, market)
    reserved_orders = defaultdict(Decimal)

    def update_reservation(order_id, asset, delta):
        order = orders[order_id]
        require(asset == order["quote" if order["side"] == "buy" else "base"],
                "reservation asset differs from order")
        key = (order_id, asset)
        require(reserved_orders[key] + delta >= 0, "order reservation shortfall")
        reserved_orders[key] += delta
    groups, delayed, reservations = defaultdict(list), defaultdict(list), defaultdict(list)
    for row in events:
        groups[utc(row["settled"])].append(row)
    for reservation in evidence.get("reservations", []):
        at = utc(reservation["at"])
        require(start <= at <= cutoff and orders[reservation["order"]]["status"] != "rejected",
                "invalid observed reservation")
        reservations[at].append(reservation)
    points = checkpoints(start, cutoff)
    unlocks = {utc(row["unlock_at"]) for row in annotations.values() if "unlock_at" in row}
    timeline = points | groups.keys() | reservations.keys() | {at for at in unlocks if start <= at <= cutoff}
    internal_seen = {}
    bridge = defaultdict(list)
    history, nav, flow_nav = [], [], []
    missing = 0
    previous = opening_value = valued(state.totals(), market, start)
    for at in sorted(timeline):
        pre = valued(state.totals(), market, at)
        bridge["marks"].append(pre - previous if pre is not None and previous is not None else None)
        for asset, quantity in delayed[at]:
            state.transfer(asset, quantity, "reserved", "available")
        for row in reservations[at]:
            asset, quantity = currency(row["asset"]), units(row["amount"])
            if row["action"] == "reserve":
                update_reservation(row["order"], asset, quantity)
                state.transfer(asset, quantity, "available", "reserved")
            else:
                require(row["action"] == "release", "invalid reservation action")
        # Apply credits before debits for events with the same settlement instant.
        for row in sorted(groups[at], key=lambda row: {"deposit": 0, "withdrawal": 2}.get(row["classification"], 1)):
            key = event_key(row)
            annotation = annotations.get(key, {})
            audit = {"id": row["id"], "account": row["account"], "created_at": row["created"],
                     "settled_at": row["settled"], "type": row["type"], "order": row["order_id"],
                     "source": row["source"], "destination": row["destination"],
                     "unlock_at": annotation.get("unlock_at"), "bucket": annotation.get("debit_bucket", "available")}
            history.append(audit)
            if row["classification"] == "internal":
                transfer = row["transfer_id"]
                first = internal_seen.get(transfer)
                audit.update(transfer=transfer, paired_at=iso(first) if first is not None else None)
                if first is not None:
                    continue
                internal_seen[transfer] = at
            if annotation.get("debit_bucket") == "reserved":
                require(row["classification"] == "trade" and row["order_id"] in orders, "unowned reservation debit")
                source = row["source"]
                update_reservation(row["order_id"], source["currency"], -Decimal(source["amount"]))
            before, after, flow, fee_rows, unknown, costs, effect = apply_event(
                row, annotation, state, market, at, bridge, delayed,
            )
            audit.update(fees=fee_rows, unknown_fee=unknown, pre_event_eur=text(before), post_event_eur=text(after),
                         external_flow_eur=text(flow), known_cost_eur=text(costs),
                         net_settlement_effect_eur=text(effect))
            if row["classification"] in ("deposit", "withdrawal"):
                flow_nav.append({"at": iso(at), "pre_flow_eur": text(before),
                                 "flow_eur": text(flow), "post_flow_eur": text(total((before, flow))),
                                 "settled_nav_eur": text(after)})
            missing += before is None or after is None or flow is None
        for row in reservations[at]:
            if row["action"] == "release":
                quantity = units(row["amount"])
                update_reservation(row["order"], row["asset"], -quantity)
                state.transfer(row["asset"], quantity, "reserved", "available")
        previous = valued(state.totals(), market, at)
        missing += pre is None or previous is None
        if at in points:
            nav.append({"at": iso(at), "nav_eur": text(previous)})
    actual = state.totals()
    thresholds = {currency(k): units(v) for k, v in evidence.get("dust_thresholds", {}).items()}
    dust = {asset: text(quantity) for asset, quantity in actual.items()
            if ZERO < quantity <= thresholds.get(asset, ZERO)}
    residuals, gap, verified = reconcile_snapshot(actual, evidence, market, cutoff, tolerance)
    mark_comparison = source_valuation(actual, evidence, market, cutoff)
    bridge_fields = ("marks", "external_flows", "trade_settlement", "costs", "rewards")
    bridge_totals = {name: total(bridge[name]) for name in bridge_fields}
    calculated = total((opening_value, *bridge_totals.values()))
    bridge_residual = calculated - previous if calculated is not None and previous is not None else None
    fill_verified = fill_gap is not None and fill_gap <= tolerance
    status = "verified" if (verified and fill_verified and not state.overdrawn and not missing
                            and bridge_residual == 0) else "unverified"
    known_fees = sum(bool(item.get("fees")) for item in history)
    unknown_fees = sum(bool(item.get("unknown_fee")) for item in history)
    unverified_controls = sum(row["residual"] is None for row in funding_reconciliation)
    return {
        "schema": "qbt.rx.actual.v1", "status": status, "start": iso(start), "cutoff": iso(cutoff),
        "reconciliation": {"absolute_gap_eur": text(gap), "tolerance_eur": text(tolerance), "assets": residuals,
                           "negative_buckets": sorted(state.overdrawn), "missing_mark_checkpoints": missing,
                           "unverified_funding_controls": unverified_controls},
        "bridge": {"opening": text(opening_value), **{name: text(value) for name, value in bridge_totals.items()},
                   "ending": text(previous), "residual": text(bridge_residual)},
        "nav": nav, "flow_nav": flow_nav, "events": history, "execution": execution,
        "fee_coverage": {"events_with_known_fees": known_fees, "events_with_unknown_fees": unknown_fees,
                         "cost_attribution": "incomplete" if unknown_fees or bridge_totals["costs"] is None
                         else "known"},
        "balances": {asset: {bucket: text(value) for bucket, value in buckets.items()}
                     for asset, buckets in sorted(state.by_asset.items())},
        "dust": dust, "dust_thresholds": {asset: text(value) for asset, value in thresholds.items()},
        "opening_basis_unknown": {row["currency"]: row["amount"] for row in flows if row["kind"] == "opening"},
        "mark_comparison": mark_comparison, "market_sha256": market.fingerprint,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("bundle", "evidence", "market", "out"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--expected-market-sha256")
    args = parser.parse_args()
    try:
        paths = {name: getattr(args, name).resolve() for name in ("bundle", "evidence", "market", "out")}
        root = Path(__file__).resolve().parents[2]
        require(not any(path.is_relative_to(root) for path in paths.values()), "use private paths outside checkout")
        market = MarketData.load(paths["market"], expected_sha256=args.expected_market_sha256)
        report = replay(load_json(paths["bundle"].read_text(encoding="utf-8")),
                        load_json(paths["evidence"].read_text(encoding="utf-8")), market)
        with open(paths["out"], "xb", opener=lambda path, flags: os.open(path, flags, 0o600)) as output:
            output.write(json_bytes(report) + b"\n")
    except (OSError, KeyError, TypeError, ValueError, ArithmeticError, AttributeError, RecursionError):
        parser.exit(2, "RX Actual failed: invalid evidence or inaccessible output\n")
    if report["status"] != "verified":
        parser.exit(3, "RX Actual reconciliation unverified. Review the private report.\n")


if __name__ == "__main__":
    main()
