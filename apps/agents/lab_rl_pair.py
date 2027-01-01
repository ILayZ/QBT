"""Read-only pairing of one registered forward holdout and one frozen policy."""

import argparse
import csv
from decimal import Decimal
from pathlib import Path

from . import lab_forward as forward
from .lab import MAX_ARTIFACT_BYTES, MAX_INPUT_BYTES, compare, encode_comparison, read_input
from .lab_prereg import canonical, digest, hex_digest, timestamp
from .lab_rl_data import HOUR, bars_csv
from .lab_rl_protocol import fields, protocol_digest
from .paper import decimal_text, json_bytes, load_json, read_bars


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def read(path):
    return read_input(path, max_bytes=MAX_ARTIFACT_BYTES)


def check_forward(folder, pins, lab):
    evidence = load_json(read(folder / "evidence.json").decode())
    plan = forward._validate_plan(evidence["plan"])
    gate = plan["gate"]
    require(plan["bar_seconds"] == 3600 and gate["lab_spec"] == lab, "cadence, funding or costs differ")
    start = timestamp(plan["start"])
    require(start.minute == start.second == 0, "expected hourly UTC opens")
    seal = {k: evidence[k] for k in ("kind", "registered_at", "plan")}
    registered = forward._parse_stamp(seal["registered_at"], precise=True)
    require(registered < start and seal["kind"] == "qbt.agent_lab.forward_registration", "invalid registration")
    parent = digest(json_bytes(seal))
    require(parent == evidence["registration_sha256"] == pins["registration_sha256"], "registration mismatch")
    bars, sha = read_bars(folder / "bars.csv", max_bytes=MAX_INPUT_BYTES)
    rows = evidence["rows"]
    n = forward._bar_size(plan)
    require(isinstance(rows, list) and len(rows) == len(bars) == n, "incomplete capture")
    require(sha == evidence["bars_sha256"] == digest(bars_csv(bars)), "forward bars mismatch")
    resets = sorted({0, gate["train"][0], *(a for a, _ in gate["holdouts"])})
    require(json_bytes(evidence["reset_bars"]) == json_bytes(resets), "wrong reset positions")
    require(json_bytes(evidence["application_delay_bars"]) == b"1", "expected a single shift")
    total = Decimal(0)
    for i, (row, bar) in enumerate(zip(rows, bars, strict=True)):
        raw = {
            **{key: plan[key] for key in forward.IDENTITY},
            "bar_open": bar.time, "open": decimal_text(bar.open), "close": decimal_text(bar.close),
            "proposal": row["proposal"], "cost_usd": row["cost_usd"],
        }
        receipt = forward._parse_stamp(row["received_at"], precise=True)
        rebuilt = forward._record_data(plan, i, raw, receipt, parent)
        parent = digest(json_bytes(rebuilt))
        require(json_bytes(row) == json_bytes(dict(rebuilt, record_sha256=parent)), f"capture mismatch at {i}")
        total += Decimal(row["cost_usd"])
    require(parent == evidence["journal_head_sha256"] == pins["journal_head_sha256"], "journal head mismatch")
    require(decimal_text(total) == evidence["reported_total_cost_usd"], "incorrect reported cost")
    actions = ["defer" if i in resets else rows[i - 1]["proposal"] for i in range(n)]
    expected = dict(lab, agent_actions=actions)
    for filename, key, spec in [
        ("comparison-spec.json", "comparison_spec_sha256", expected),
        ("shadow-spec.json", "gate_spec_sha256", dict(gate, lab_spec=expected)),
    ]:
        payload = read(folder / filename)
        require(payload == canonical(spec) and digest(payload) == evidence[key], f"{filename}: shift or spec mismatch")
    idx = pins["holdout"]
    require(type(idx) is int and 0 <= idx < len(gate["holdouts"]), "invalid holdout")
    a, b = gate["holdouts"][idx]
    require(a % lab["every_bars"] == 0, "funding phase differs from the local RL schedule")
    return plan, bars[a:b], rows[a:b], actions[a:b], a


def check_rl(rl, plan, protocol, bars, sha):
    fields(rl, {
        "version", "split", "fold", "feed_id", "symbol", "algorithm", "seed", "checkpoint_sha256",
        "protocol_sha256", "bars_sha256", "features_sha256", "training_end_exclusive", "rows",
    })
    require(rl["version"] == "qbt-rl-proposals-v1", "unknown raw proposal version")
    require(rl["feed_id"] == plan["feed_id"] and rl["symbol"] == "BTC/USD", "feed or symbol mismatch")
    require(rl["bars_sha256"] == sha and rl["protocol_sha256"] == protocol_digest(protocol), "data or plan mismatch")
    require(hex_digest(rl["checkpoint_sha256"]) and hex_digest(rl["features_sha256"]), "missing policy hashes")
    require(rl["algorithm"] in protocol["search"]["algorithms"], "unregistered algorithm")
    require(type(rl["seed"]) is int and rl["seed"] in protocol["search"]["seeds"], "unregistered seed")
    idx = rl["fold"]
    require(type(idx) is int and 0 <= idx < len(protocol["folds"]), "unknown fold")
    fold = protocol["folds"][idx]
    require(rl["training_end_exclusive"] == fold["validation_start"], "wrong training cutoff")
    start, end = bars[0].timestamp, bars[-1].timestamp + HOUR
    if rl["split"] == "forward":
        require(start >= timestamp(fold["test_end"]), "forward data overlaps history")
    else:
        require(rl["split"] in ("validation", "test"), "unsupported split")
        lo, hi = ("validation_start", "test_start") if rl["split"] == "validation" else ("test_start", "test_end")
        require((start, end) == (timestamp(fold[lo]), timestamp(fold[hi])), "window mismatch")
    rows = rl["rows"]
    require(isinstance(rows, list) and len(rows) == len(bars), "missing or extra RL proposals")
    for i, (bar, row) in enumerate(zip(bars, rows, strict=True)):
        fields(row, {"timestamp", "proposal", "applied_bar"})
        require(row["timestamp"] == bar.time, f"RL timestamp mismatch at {i}")
        require(row["proposal"] in ("buy", "defer"), f"invalid proposal at {i}")
        expected = i + 1 if i + 1 < len(rows) else None
        require(json_bytes(row["applied_bar"]) == json_bytes(expected), f"wrong application index at {i}")


def pair(folder, rl_bytes, protocol, pins):
    fields(pins, {"registration_sha256", "journal_head_sha256", "rl_sha256", "protocol_sha256", "holdout"})
    require(protocol_digest(protocol) == pins["protocol_sha256"], "untrusted protocol")
    require(digest(rl_bytes) == pins["rl_sha256"], "raw RL digest mismatch")
    lab = protocol["lab"]
    plan, bars, llm, actions, start = check_forward(folder, pins, lab)
    prices = bars_csv(bars)
    sha = digest(prices)
    rl = load_json(rl_bytes.decode())
    check_rl(rl, plan, protocol, bars, sha)
    rows = rl["rows"]
    shifted = ["defer"] + [r["proposal"] for r in rows[:-1]]
    reports = {}
    for name, stream in (("llm", actions), ("rl", shifted)):
        reports[name] = compare(bars, sha, dict(lab, agent_actions=stream), start_bar=start)
    left, right = reports.values()
    require(left["schedule"] == right["schedule"], "eligible tranches differ")
    for key in ("dca", "rule"):
        require(left["participants"][key] == right["participants"][key], f"{key} mismatch")
    funds = {p["metrics"]["contributed"] for rep in reports.values() for p in rep["participants"].values()}
    require(len(funds) == 1, "unequal funding")
    audit = []
    for i, (record, proposal) in enumerate(zip(llm, rows, strict=True)):
        audit.append({
            "slot": start + i, "timestamp": proposal["timestamp"], "bar_sha256": record["observation_sha256"],
            "llm": record["proposal"], "rl": proposal["proposal"], "applied_bar": proposal["applied_bar"],
            "reported_cost_usd": record["cost_usd"],
        })
    artifacts = {"bars.csv": prices, **{f"{k}.json": encode_comparison(v) for k, v in reports.items()}}
    count = len(left["schedule"])
    blocks = count // protocol["analysis"]["block_days"]
    reasons = ["prior exposure, checkpoint freeze and information parity not independently attested"]
    if blocks < protocol["analysis"]["minimum_complete_blocks"]:
        reasons.append("insufficient complete blocks")
    coverage = {
        "version": "qbt-rl-pair-v1", "status": "diagnostic-only", "winner": None, "exclusions": reasons,
        "pins": pins, "matched_slots": len(bars), "eligible_tranches": count, "complete_blocks": blocks,
        "contributed_usd": funds.pop(), "observations": audit,
        "llm": {k: plan[k] for k in (*forward.IDENTITY, "engine_git_sha")},
        "rl": {k: v for k, v in rl.items() if k != "rows"},
        "information": {"llm": "registered observation, prompt context unverified",
                        "rl": protocol["search"]["features"]},
        "files": {name: digest(raw) for name, raw in artifacts.items()},
    }
    return {**artifacts, "coverage.json": canonical(coverage)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("forward", "rl", "protocol", "pins", "out"):
        parser.add_argument("--" + name, type=Path, required=True)
    args = parser.parse_args()
    try:
        try:
            files = pair(args.forward, read(args.rl), load_json(read(args.protocol).decode()),
                         load_json(read(args.pins).decode()))
        except (ValueError, KeyError, TypeError, OSError, ArithmeticError, csv.Error, RecursionError) as exc:
            files = {"coverage.json": canonical({"status": "excluded", "winner": None, "exclusions": [str(exc)]})}
        args.out.mkdir(parents=True)
        for name, data in files.items():
            (args.out / name).write_bytes(data)
        if len(files) == 1:
            parser.exit(2, "Unmatched evidence. See coverage.json.\n")
    except OSError as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
