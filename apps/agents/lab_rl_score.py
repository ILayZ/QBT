"""Offline, paired summary statistics for the registered hourly RL protocol."""

import math
import random
from decimal import Decimal
from statistics import fmean

from .lab import compare
from .lab_rl_protocol import ANALYSIS, SEARCH

ALGORITHMS = SEARCH["algorithms"]


def relative(value, baseline):
    return 10000 * (value / baseline - 1) if baseline else None


def paired(folds):
    """Average seeds upstream. Preserve each fold's block count and reuse indices across arms."""
    size = ANALYSIS["block_days"]
    groups, tails = [], []
    for fold in folds:
        names = ["dca", *ALGORITHMS]
        rows = list(zip(*(fold[name] for name in names), strict=True))
        n = len(rows) // size
        tails.append(len(rows) % size)
        groups.append([
            tuple(map(math.fsum, zip(*rows[i:i + size], strict=True)))
            for i in range(0, n * size, size)
        ])
    blocks = [row for group in groups for row in group]
    intervals = {}
    report = {"complete_blocks": len(blocks), "trailing_tranches_by_fold": tails, "intervals": intervals}
    totals = list(map(math.fsum, zip(*blocks, strict=True))) if blocks else [0] * len(names)
    for j, name in enumerate(ALGORITHMS, 1):
        intervals[name] = {"verdict": "inconclusive", "ci_bps": None, "delta_bps": relative(totals[j], totals[0])}
    if len(blocks) < ANALYSIS["minimum_complete_blocks"] or not totals[0]:
        report["reason"] = "insufficient complete weeks or undefined DCA ratio"
        return report
    rng = random.Random(ANALYSIS["bootstrap_seed"])
    samples = {name: [] for name in ALGORITHMS}
    for _ in range(ANALYSIS["resamples"]):
        draw = [row for group in groups if group for row in rng.choices(group, k=len(group))]
        sums = list(map(math.fsum, zip(*draw, strict=True)))
        if not sums[0]:
            report["reason"] = "undefined resampled DCA ratio"
            return report
        for j, name in enumerate(ALGORITHMS, 1):
            samples[name].append(relative(sums[j], sums[0]))
    tail = float(ANALYSIS["family_alpha"]) / (2 * len(ALGORITHMS))
    for name, values in samples.items():
        values.sort()
        low = values[math.ceil(tail * len(values)) - 1]
        high = values[math.ceil((1 - tail) * len(values)) - 1]
        if math.isclose(low, high, abs_tol=1e-9, rel_tol=1e-12):
            intervals[name]["reason"] = "degenerate resamples"
            continue
        threshold = ANALYSIS["minimum_relative_bps"]
        verdict = "useful" if low > threshold else "ruled-out" if high <= threshold else "inconclusive"
        intervals[name].update(verdict=verdict, ci_bps=[low, high])
    return report


def series(participant, deposit):
    quantities = [
        float(Decimal(event.get("quantity", "0")) / Decimal(deposit))
        for event in participant["events"] if event["event"] in ("fill", "dust")
    ]
    if not quantities:
        raise ValueError("no admitted tranches")
    last = next(e for e in reversed(participant["events"]) if e["event"] == "observation")
    metrics = {k: float(v) for k, v in participant["metrics"].items()}
    metrics.update(residual_cash=float(last["cash"]), forced_rate=metrics["forced"] / len(quantities))
    return quantities, metrics


def panel(bars, sha, spec, streams, *, valuation_only=frozenset()):
    """The comparator owns funding, deadlines and execution. Streams here are raw proposals."""
    participants = {}
    for name, variants in {"lagged": [["buy"] * len(bars)], **streams}.items():
        participants[name] = []
        for raw in variants:
            if len(raw) != len(bars) or any(action not in ("buy", "defer") for action in raw):
                raise ValueError("invalid or missing proposal")
            shifted = ["defer", *raw[:-1]]
            result = compare(bars, sha, dict(spec, agent_actions=shifted),
                             valuation_only=valuation_only)["participants"]
            for key in ("dca", "rule"):
                participants.setdefault(key, [result[key]])
            participants[name].append(result["agent"])
    arms, tranches = {}, {}
    for name, policies in participants.items():
        rows, metrics = zip(*(series(p, spec["contribution"]) for p in policies), strict=True)
        tranches[name] = [fmean(values) for values in zip(*rows, strict=True)]
        arms[name] = {key: fmean(m[key] for m in metrics) for key in metrics[0]}
        arms[name].update(btc_per_usd=fmean(tranches[name]), seeds=len(policies))
    if len({arm["contributed"] for arm in arms.values()}) != 1:
        raise ValueError("unequal funding")
    for arm in arms.values():
        arm["delta_vs_dca"] = arm["btc_per_usd"] - arms["dca"]["btc_per_usd"]
        arm["gross_vs_dca_usd"] = arm["final_equity"] - arms["dca"]["final_equity"]
        if "llm" in arms:
            arm["delta_vs_llm"] = arm["btc_per_usd"] - arms["llm"]["btc_per_usd"]
    return {"mark_usd": float(bars[-1].close), "arms": arms, "tranches": tranches}


def aggregate(folds):
    data = [f["tranches"] for f in folds]
    summary = paired(data)
    scores = {name: fmean(value for fold in data for value in fold[name]) for name in data[0]}
    summary["arms"] = {
        name: {"btc_per_usd": value, "delta_vs_dca": value - scores["dca"]} for name, value in scores.items()
    }
    return summary


def costs(reported, cpu_inference, cpu_training, gross_usd):
    """Amounts are USD for the panel. Collector reports are rounded estimates, never billed amounts."""
    if any(v is not None and (not math.isfinite(v) or v < 0) for v in [*reported, cpu_inference, cpu_training]):
        raise ValueError("invalid cost")
    estimate = math.fsum(reported) if reported and None not in reported else None
    known = None not in (estimate, cpu_inference, cpu_training)
    return {
        "billed_usd": None, "reported_llm_estimate_usd": estimate,
        "estimated_cpu_inference_usd": cpu_inference, "amortized_training_usd": cpu_training,
        "verified_net_rl_vs_llm_usd": None, "receipts": "unverified",
        "hypothetical_net_rl_vs_llm_usd": gross_usd + estimate - cpu_inference - cpu_training if known else None,
    }
