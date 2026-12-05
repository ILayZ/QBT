"""Model-independent comparison and replay of the offline paper simulator."""

import argparse
import csv
import re
import sys
from dataclasses import dataclass
from decimal import ROUND_DOWN, ROUND_HALF_EVEN, Decimal, localcontext
from itertools import combinations
from pathlib import Path

from .paper import (
    Bar,
    DecisionProvider,
    InvalidInput,
    ScriptedProvider,
    Settings,
    Snapshot,
    decimal_text,
    hash_bytes,
    json_bytes,
    load_json,
    parse_decimal,
    read_bars,
    replay_paper,
    run_paper,
)

_ID = re.compile(r"[a-z][a-z0-9_-]{0,47}")
_TAG = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}")
_STEP = Decimal("0.00000001")
_BASELINE_ID = "scheduled_dca_fixture"
_SETUP = {
    "kind": "local_paper_fixture",
    "simulator": "next_open_target_v1",
    "fee_fraction": "0",
    "slippage_fraction": "0",
    "quantity_step": "0.00000001",
    "independent_accounts": True,
    "venue_or_qbt_engine_parity": False,
}


def _object(raw: object, fields: set[str], context: str, *, optional: set[str] | None = None) -> dict:
    if not isinstance(raw, dict) or not fields <= raw.keys() or raw.keys() - fields - (optional or set()):
        raise InvalidInput(f"invalid fields in {context}")
    return raw


def _tag(raw: object, context: str) -> str:
    if not isinstance(raw, str) or not _TAG.fullmatch(raw) or any(
        part.lower() == "latest" for part in re.split(r"[/_:.\-]", raw)
    ):
        raise InvalidInput(f"{context} requires an explicit, immutable version label")
    return raw


@dataclass(frozen=True)
class Baseline:
    """Fixed quote contribution approximated via the simulator's target-weight vocabulary."""

    quote_per_interval: Decimal
    every_bars: int

    @classmethod
    def from_value(cls, raw: object) -> "Baseline":
        v = _object(raw, {"quote_per_interval", "every_bars"}, "baseline")
        amount = parse_decimal(v["quote_per_interval"], "quote_per_interval", positive=True)
        interval = v["every_bars"]
        if type(interval) is not int or not 1 <= interval <= 10_000:
            raise InvalidInput("every_bars must be an integer from 1 to 10000")
        return cls(amount, interval)


@dataclass(frozen=True)
class ScheduledDcaFixture:
    config: Baseline
    max_weight: Decimal

    def propose(self, snapshot: Snapshot) -> dict[str, str]:
        return _scheduled_proposal(self.config, self.max_weight, snapshot)


def _scheduled_proposal(config: Baseline, max_weight: Decimal, snapshot: Snapshot) -> dict[str, str]:
    if snapshot.bar_index % config.every_bars != 0:
        return {"action": "hold"}
    with localcontext() as ctx:
        ctx.prec = 64
        ctx.rounding = ROUND_HALF_EVEN
        ctx.clear_traps()
        invested = snapshot.quantity * snapshot.closed_bar.close
        available = min(
            config.quote_per_interval,
            snapshot.cash,
            snapshot.equity * max_weight - invested,
        )
        if available <= 0:
            return {"action": "hold"}
        target = ((invested + available) / snapshot.equity).quantize(_STEP, rounding=ROUND_DOWN)
        if target * snapshot.equity <= invested:
            return {"action": "hold"}
        return {"action": "target_weight", "weight": decimal_text(target)}


@dataclass(frozen=True)
class Candidate:
    """Provider-neutral participant. Identity and costs are supplied by the experimenter."""

    id: str
    provider: str
    model: str
    revision: str
    policy: DecisionProvider
    cost: dict | None = None


def _model_identity(raw: object) -> dict:
    row = _object(raw, {"id", "provider", "model", "revision"}, "model identity")
    id_ = row["id"]
    if not isinstance(id_, str) or not _ID.fullmatch(id_) or id_ == _BASELINE_ID:
        raise InvalidInput("invalid or reserved participant id")
    return {
        "id": id_,
        "provider": _tag(row["provider"], "provider"),
        "model": _tag(row["model"], "model"),
        "revision": _tag(row["revision"], "revision"),
    }


def _cost(raw: object) -> dict:
    if raw is None:
        return {"status": "unavailable", "amount_usd": None, "source": None}
    v = _object(raw, {"amount_usd", "source"}, "cost")
    amount = parse_decimal(v["amount_usd"], "amount_usd")
    if v["source"] not in ("fixture_estimate", "provider_receipt"):
        raise InvalidInput("cost source must be fixture_estimate or provider_receipt")
    return {"status": "reported", "amount_usd": decimal_text(amount), "source": v["source"]}


def _model_cost_from_report(raw: object) -> dict:
    entry = _object(raw, {"status", "amount_usd", "source"}, "reported cost")
    if entry["status"] == "unavailable":
        return _cost(None)
    if entry["status"] == "reported":
        return _cost({"amount_usd": entry["amount_usd"], "source": entry["source"]})
    raise InvalidInput("invalid model cost status")


def _settings_record(settings: Settings) -> dict:
    return {
        "symbol": settings.symbol,
        "initial_cash": decimal_text(settings.initial_cash),
        "max_weight": decimal_text(settings.max_weight),
    }


def _baseline_identity(baseline: Baseline) -> dict:
    return {
        "id": _BASELINE_ID,
        "type": "scheduled_dca_fixture",
        "revision": 1,
        "quote_per_interval": decimal_text(baseline.quote_per_interval),
        "every_bars": baseline.every_bars,
    }


def _metrics(events: list[dict], initial_cash: Decimal) -> dict:
    peak = initial_cash
    drawdown = Decimal(0)
    traded = Decimal(0)
    counts = {"allow": 0, "hold": 0, "reject": 0}
    fills = 0
    with localcontext() as ctx:
        ctx.prec = 64
        ctx.rounding = ROUND_HALF_EVEN
        ctx.clear_traps()
        for event in events:
            kind = event["event"]
            if kind == "closed_bar":
                equity = Decimal(event["equity"])
                peak = max(peak, equity)
                drawdown = max(drawdown, (peak - equity) / peak)
            elif kind == "paper_fill":
                fills += 1
                traded += Decimal(event["price"]) * Decimal(event["quantity"])
            elif kind == "risk_decision":
                counts[event["outcome"]] += 1
        final = Decimal(events[-1]["equity"])
        proposals = sum(counts.values())
        return {
            "final_equity": decimal_text(final),
            "total_return": _ratio((final - initial_cash) / initial_cash),
            "max_drawdown": _ratio(drawdown),
            "gross_traded_quote": decimal_text(traded),
            "turnover_over_initial_cash": _ratio(traded / initial_cash),
            "proposals": proposals,
            "risk_outcomes": counts,
            "risk_rejection_rate": _ratio(Decimal(counts["reject"]) / proposals),
            "fills": fills,
        }


def _ratio(number: Decimal) -> str:
    # Division above is fixed-precision; display a deterministic rate, not binary floats.
    return decimal_text(number.quantize(_STEP, rounding=ROUND_HALF_EVEN))


def _verified_events(bars: list[Bar], data_sha: str, settings: Settings, journal: bytes) -> list[dict]:
    replay_paper(bars, data_sha, journal)
    events = [load_json(line) for line in journal.decode("ascii").splitlines()]
    header = events[0]
    if any(header.get(k) != v for k, v in _settings_record(settings).items()):
        raise InvalidInput("participant journal settings differ from the shared experiment")
    return events


def _build_report(
    bars: list[Bar], data_sha: str, settings: Settings, baseline: Baseline, entries: list[tuple[dict, dict, bytes]]
) -> dict:
    participants = []
    proposals = {}
    for identity, cost, journal in entries:
        id_ = identity["id"]
        events = _verified_events(bars, data_sha, settings, journal)
        proposals[id_] = [event["proposal"] for event in events if event["event"] == "proposal"]
        if id_ == _BASELINE_ID:
            closed = [event for event in events if event["event"] == "closed_bar"]
            expected = [
                _scheduled_proposal(
                    baseline,
                    settings.max_weight,
                    Snapshot(
                        settings.symbol,
                        i,
                        bars[i],
                        Decimal(event["cash"]),
                        Decimal(event["quantity"]),
                        Decimal(event["equity"]),
                    ),
                )
                for i, event in enumerate(closed)
            ]
            if expected != proposals[id_]:
                raise InvalidInput("baseline journal does not match the recorded schedule")
        participants.append(
            {
                "identity": identity,
                "cost": cost,
                "metrics": _metrics(events, settings.initial_cash),
                "journal_sha256": hash_bytes(journal),
                "journal_jsonl": journal.decode("ascii"),
            }
        )
    pairs = [
        {
            "left": left,
            "right": right,
            "different_proposals": sum(a != b for a, b in zip(proposals[left], proposals[right], strict=True)),
            "compared_bars": len(bars),
        }
        for left, right in combinations(proposals, 2)
    ]
    differences = [
        {"bar": i, "timestamp": bar.time, "proposals": {id_: p[i] for id_, p in proposals.items()}}
        for i, bar in enumerate(bars)
        if any(p[i] != proposals[_BASELINE_ID][i] for p in proposals.values())
    ]
    return {
        "schema_version": 1,
        "execution": _SETUP,
        "dataset": {"sha256": data_sha, "bars": len(bars), "first": bars[0].time, "last": bars[-1].time},
        "settings": _settings_record(settings),
        "participants": participants,
        "pairwise_comparison": pairs,
        "differences": differences,
    }


def evaluate(
    bars: list[Bar], data_sha: str, settings: Settings, baseline: Baseline, candidates: tuple[Candidate, Candidate]
) -> bytes:
    if len(candidates) != 2 or candidates[0].id == candidates[1].id:
        raise InvalidInput("exactly two distinctly named models are required")
    metadata = [
        (
            _model_identity({"id": c.id, "provider": c.provider, "model": c.model, "revision": c.revision}),
            _cost(c.cost),
            c.policy,
        )
        for c in candidates
    ]
    entries = [
        (
            _baseline_identity(baseline),
            {"status": "not_applicable", "amount_usd": "0", "source": None},
            run_paper(bars, data_sha, settings, ScheduledDcaFixture(baseline, settings.max_weight)),
        )
    ]
    entries.extend((identity, cost, run_paper(bars, data_sha, settings, policy)) for identity, cost, policy in metadata)
    return json_bytes(_build_report(bars, data_sha, settings, baseline, entries)) + b"\n"


def verify_report(bars: list[Bar], data_sha: str, report: bytes) -> bytes:
    raw = load_json(report.decode("ascii"))
    v = _object(
        raw,
        {"schema_version", "execution", "dataset", "settings", "participants", "pairwise_comparison", "differences"},
        "report",
    )
    s = _object(v["settings"], {"symbol", "initial_cash", "max_weight"}, "settings")
    settings = Settings.from_values(s["symbol"], s["initial_cash"], s["max_weight"])
    people = v["participants"]
    if not isinstance(people, list) or len(people) != 3:
        raise InvalidInput("report must contain baseline and two candidates")
    entries = []
    baseline = None
    for i, person in enumerate(people):
        p = _object(person, {"identity", "cost", "metrics", "journal_sha256", "journal_jsonl"}, "participant")
        if not isinstance(p["journal_jsonl"], str):
            raise InvalidInput("journal must be JSONL text")
        journal = p["journal_jsonl"].encode("ascii")
        if i == 0:
            b = _object(p["identity"], {"id", "type", "revision", "quote_per_interval", "every_bars"}, "baseline")
            baseline = Baseline.from_value({
                "quote_per_interval": b["quote_per_interval"], "every_bars": b["every_bars"],
            })
            identity = _baseline_identity(baseline)
            cost = {"status": "not_applicable", "amount_usd": "0", "source": None}
        else:
            identity = _model_identity(p["identity"])
            cost = _model_cost_from_report(p["cost"])
        entries.append((identity, cost, journal))
    assert baseline is not None
    if entries[1][0]["id"] == entries[2][0]["id"]:
        raise InvalidInput("candidate ids in report must be distinct")
    result = json_bytes(_build_report(bars, data_sha, settings, baseline, entries)) + b"\n"
    if result != report:
        raise InvalidInput("report differs from replayed canonical evaluation")
    return result


def _from_spec(raw: object, count: int) -> tuple[Settings, Baseline, tuple[Candidate, Candidate]]:
    v = _object(raw, {"version", "symbol", "initial_cash", "max_weight", "baseline", "models"}, "spec")
    if type(v["version"]) is not int or v["version"] != 1:
        raise InvalidInput("unsupported evaluation spec version")
    settings = Settings.from_values(v["symbol"], v["initial_cash"], v["max_weight"])
    baseline = Baseline.from_value(v["baseline"])
    choices = v["models"]
    if not isinstance(choices, list) or len(choices) != 2:
        raise InvalidInput("spec requires exactly two models")
    models = []
    for raw_choice in choices:
        req = {"id", "provider", "model", "revision"}
        choice = _object(raw_choice, req | {"proposals"}, "model", optional={"cost"})
        ident = _model_identity({k: choice[k] for k in req})
        models.append(
            Candidate(
                **ident,
                policy=ScriptedProvider.from_values(choice["proposals"], count),
                cost=choice.get("cost"),
            )
        )
    return settings, baseline, (models[0], models[1])


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="compare two captured model streams to the scheduled baseline")
    run.add_argument("--bars", type=Path, required=True)
    run.add_argument("--spec", type=Path, required=True)
    replay = commands.add_parser("replay", help="verify and reproduce a report without invoking models")
    replay.add_argument("--bars", type=Path, required=True)
    replay.add_argument("--report", type=Path, required=True)
    args = parser.parse_args()
    try:
        bars, data_sha = read_bars(args.bars)
        if args.command == "run":
            config = _from_spec(load_json(args.spec.read_text(encoding="utf-8")), len(bars))
            result = evaluate(bars, data_sha, *config)
        else:
            result = verify_report(bars, data_sha, args.report.read_bytes())
        sys.stdout.buffer.write(result)
    except (OSError, ValueError, csv.Error, ArithmeticError) as error:
        parser.exit(2, f"agents evaluation: {error}\n")


if __name__ == "__main__":
    main()
