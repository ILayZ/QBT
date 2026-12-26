"""Offline estimate of Agent Lab incremental value from one forward journal."""

from __future__ import annotations

import argparse
import re
import sqlite3
from contextlib import closing
from decimal import Context, Decimal, localcontext
from pathlib import Path

from . import lab
from . import lab_collector as collector
from . import lab_forward as forward
from .paper import Bar, InvalidInput, decimal_text, hash_bytes, json_bytes, load_json

REPORT = "qbt.agent_lab.cost.v1"
COMMON = {
    "slot", "state", "started_at", "provider", "model", "config_sha256",
    "request_sha256", "reserved_nano_usd",
}
SETTLED = COMMON | {
    "failure", "finished_at", "input_tokens", "output_tokens", "estimated_cost_nano_usd",
}


def _nano_usd(value: int) -> Decimal:
    return Decimal(value).scaleb(-9)


def _cost_receipt(config, config_sha: str, plan: dict, slot: int, raw: bytes, capture: dict | None) -> dict:
    if not isinstance(raw, bytes) or len(raw) > 8192:
        raise InvalidInput("oversized collector receipt")
    item = load_json(raw.decode("ascii"))
    if not isinstance(item, dict):
        raise InvalidInput("invalid collector receipt")
    state = item.get("state")
    fields = COMMON if state == "reserved" else SETTLED | (
        {"proposal", "record_sha256"} if state == "captured" else set()
    )
    if state not in ("reserved", "failed", "captured") or fields != set(item):
        raise InvalidInput("invalid collector receipt fields or state")
    if (
        type(item["slot"]) is not int or item["slot"] != slot
        or item["provider"] != config.provider or item["model"] != config.model
        or item["config_sha256"] != config_sha
        or not isinstance(item["request_sha256"], str)
        or not forward.SHA.fullmatch(item["request_sha256"])
        or type(item["reserved_nano_usd"]) is not int
        or item["reserved_nano_usd"] != config.reservation
    ):
        raise InvalidInput("collector receipt identity or reservation mismatch")
    _, close, deadline = forward._bounds(plan, slot)
    started = forward._parse_stamp(item["started_at"], precise=True)
    if not close <= started < deadline:
        raise InvalidInput("reservation outside receipt window")
    if (state == "captured") != (capture is not None):
        raise InvalidInput("capture and collector receipt disagree")
    entry = {
        "slot": slot, "state": state, "request_sha256": item["request_sha256"],
        "started_at": item["started_at"], "finished_at": None,
        "reserved_nano_usd": config.reservation, "estimated_nano_usd": None,
        "input_tokens": None, "output_tokens": None, "cached_input_tokens": None,
        "reasoning_tokens": None, "failure": None, "receipt_elapsed_us": None,
    }
    if state == "reserved":
        return entry
    finished = forward._parse_stamp(item["finished_at"], precise=True)
    failure = item["failure"]
    if (state == "captured" and (failure is not None or not started <= finished < deadline)) or (
        state == "failed" and (not isinstance(failure, str) or not re.fullmatch(r"[a-z_]{1,40}", failure))
    ):
        raise InvalidInput("invalid terminal collector receipt")
    tokens = item["input_tokens"], item["output_tokens"]
    cost = item["estimated_cost_nano_usd"]
    if not all(token is None or (type(token) is int and 0 <= token <= collector.gateway.MAX_RECEIPT_TOKENS)
               for token in tokens):
        raise InvalidInput("invalid token evidence")
    expected = None if None in tokens else collector._cost_nano(config, *tokens)
    if cost != expected or (cost is not None and type(cost) is not int):
        raise InvalidInput("receipt estimate disagrees with frozen pricing")
    if state == "captured":
        if (
            cost is None or tokens[0] > config.input_token_cap or tokens[1] > config.output_token_cap
            or capture["record_sha256"] != item["record_sha256"] or capture["proposal"] != item["proposal"]
            or capture["received_at"] != item["finished_at"]
            or Decimal(capture["cost_usd"]) != Decimal((cost + 9) // 10).scaleb(-8)
        ):
            raise InvalidInput("capture does not match priced receipt")
    # Failed calls may have counters from the wrong provider/model or a
    # rejected billing response. They are never treated as known/free spend.
    elapsed = finished - started
    return {
        **entry,
        "estimated_nano_usd": cost if state == "captured" else None,
        "input_tokens": tokens[0], "output_tokens": tokens[1], "failure": failure,
        "finished_at": item["finished_at"],
        "receipt_elapsed_us": (elapsed.days * 86400 + elapsed.seconds) * 1_000_000 + elapsed.microseconds
        if finished >= started else None,
    }


def _comparison(plan: dict, captures: list[dict], cost: Decimal, currency: str) -> dict:
    gate = plan["gate"]
    reset = {0, gate["train"][0], *(window[0] for window in gate["holdouts"])}
    actions = ["defer" if i in reset else captures[i - 1]["proposal"] for i in range(len(captures))]
    spec = {**gate["lab_spec"], "agent_actions": actions}
    csv = "timestamp,open,close\n" + "".join(
        "{bar_open},{open},{close}\n".format(**row["observation"]) for row in captures
    )
    bars = [
        Bar(forward._parse_stamp(row["observation"]["bar_open"]), Decimal(row["observation"]["open"]),
            Decimal(row["observation"]["close"])) for row in captures
    ]
    artifact = lab.compare(bars, hash_bytes(csv.encode("ascii")), spec)
    metrics = {name: artifact["participants"][name]["metrics"] for name in ("dca", "rule", "agent")}
    # This comparator has common capital flows by construction. The final
    # equity difference already includes simulated trading fees/slippage.
    if len({item["contributed"] for item in metrics.values()}) != 1:
        raise InvalidInput("comparison has unequal cash flows")
    comparisons = {}
    contributed = Decimal(metrics["agent"]["contributed"])
    capital = Decimal(spec["initial_cash"]) + contributed
    pnl = {name: Decimal(item["final_equity"]) - capital for name, item in metrics.items()}
    for name in ("dca", "rule"):
        increment = pnl["agent"] - pnl[name]
        comparisons[name] = {
            "baseline_pnl_quote": decimal_text(pnl[name]),
            "agent_pnl_quote_before_ai_cost": decimal_text(pnl["agent"]),
            "incremental_pnl_quote_before_ai_cost": decimal_text(increment),
            "estimated_incremental_net_value_usd": (
                decimal_text(increment - cost) if currency == "USD" else None
            ),
        }
    return {
        "status": "estimated" if currency == "USD" else "incomparable_currency",
        "scope": "whole_registered_window",
        "comparison_sha256": hash_bytes(lab.encode_comparison(artifact)),
        "comparison_spec_sha256": hash_bytes(json_bytes(spec) + b"\n"),
        "dataset_sha256": artifact["dataset"]["sha256"],
        "initial_cash_quote": spec["initial_cash"],
        "contributed_quote": decimal_text(contributed),
        "trading_costs_quote": {
            name: {"fees": item["fees"], "slippage": item["slippage_cost"]}
            for name, item in metrics.items()
        },
        "baselines": comparisons,
        "infrastructure_cost_usd": None,
    }


def report(journal: Path, *, quote_currency: str) -> dict:
    """Inspect one consistent read-only snapshot; never contact a provider."""
    if not isinstance(quote_currency, str) or not re.fullmatch(r"[A-Z]{3,8}", quote_currency):
        raise InvalidInput("quote currency must be an uppercase currency code")
    with closing(sqlite3.connect(journal.resolve().as_uri() + "?mode=ro", uri=True, isolation_level=None)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        seal, origin = forward._get_registration(db)
        plan = seal["plan"]
        slots = forward._bar_size(plan)
        config, config_sha = collector._config(db)
        if (
            config.model != plan["model_id"] or config.max_calls < slots
            or slots * config.reservation > config.max_reserved_nano_usd
        ):
            raise InvalidInput("collector configuration differs from registered limits")
        captures = forward._verified_rows(db, seal, origin)
        receipts = []
        for i, (slot, raw) in enumerate(db.execute("SELECT slot, receipt FROM collector_attempt ORDER BY slot")):
            if slot != i or i >= slots:
                raise InvalidInput("collector attempt sequence mismatch")
            receipts.append(_cost_receipt(config, config_sha, plan, slot, raw,
                                          captures[i] if i < len(captures) else None))
        if not len(captures) <= len(receipts) <= len(captures) + 1:
            raise InvalidInput("capture and attempt count mismatch")
        if len({r["request_sha256"] for r in receipts}) != len(receipts):
            raise InvalidInput("duplicate collector request digest")
    captured = len(captures)
    failed = sum(r["state"] == "failed" for r in receipts)
    reserved = sum(r["state"] == "reserved" for r in receipts)
    priced = [r["estimated_nano_usd"] for r in receipts if r["estimated_nano_usd"] is not None]
    unknown = len(receipts) - len(priced)
    complete = captured == slots
    known = sum(priced)
    with localcontext(Context(prec=128)):
        usd = _nano_usd(known)
        result = {
            "schema": REPORT,
            "registration_sha256": origin,
            "journal_head_sha256": captures[-1]["record_sha256"] if captures else None,
            "provider": config.provider,
            "model": config.model,
            "pricing_config_sha256": config_sha,
            "input_nano_usd_per_token": config.input_nano_usd_per_token,
            "output_nano_usd_per_token": config.output_nano_usd_per_token,
            "request_currency": "USD",
            "quote_currency": quote_currency,
            "quote_currency_source": "operator_assertion",
            "symbol": plan["gate"]["lab_spec"]["symbol"],
            "registered_slots": slots,
            "attempts": len(receipts),
            "accepted_proposals": captured,
            "failed_attempts": failed,
            "unsettled_attempts": reserved,
            "priced_estimated_attempts": len(priced),
            "unknown_spend_attempts": unknown,
            "unattempted_slots": slots - len(receipts),
            "reserved_nano_usd": len(receipts) * config.reservation,
            "unknown_attempt_reservations_nano_usd": unknown * config.reservation,
            "known_estimated_spend_nano_usd": known,
            "capture_reported_cost_usd": decimal_text(sum(
                (Decimal(row["cost_usd"]) for row in captures), Decimal(0)
            )),
            "total_estimated_spend_usd": decimal_text(usd) if unknown == 0 else None,
            "total_billed_spend_usd": None,
            "estimated_cost_per_attempt_usd": (
                decimal_text((usd / len(receipts)).quantize(Decimal("1e-12"))) if receipts and unknown == 0 else None
            ),
            "estimated_cost_per_accepted_proposal_usd": (
                decimal_text((usd / captured).quantize(Decimal("1e-12"))) if captured and unknown == 0 else None
            ),
            "net_value": _comparison(plan, captures, usd, quote_currency) if complete and not unknown else {
                "status": "incomplete_or_unknown_spend",
            },
            "attempt_evidence": receipts,
            "actual_billing_reconciled": False,
            "independent_provenance_verified": False,
            "promotion_authorized": False,
        }
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--journal", type=Path, required=True)
    parser.add_argument("--quote-currency", required=True, help="operator-attested units of simulated cash")
    args = parser.parse_args()
    try:
        result = report(args.journal, quote_currency=args.quote_currency)
        print(json_bytes(result).decode("ascii"))
    except (OSError, sqlite3.Error, ValueError, ArithmeticError, KeyError, TypeError, RecursionError) as error:
        parser.exit(2, f"Agent Lab cost: {str(error)!r}\n")


if __name__ == "__main__":
    main()
