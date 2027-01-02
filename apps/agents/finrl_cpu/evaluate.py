"""Score externally pinned, trusted local checkpoints on authorized unsealed folds."""

import argparse
import io
import tempfile
from decimal import Decimal
from pathlib import Path

from apps.agents.lab_prereg import canonical, digest
from apps.agents.lab_rl_protocol import protocol_digest
from apps.agents.lab_rl_score import ALGORITHMS, aggregate, costs, panel
from apps.agents.paper import load_json, read_bars

from .train import select, verified


def require(condition, why):
    if not condition:
        raise ValueError(why)


def locked(ledger, protocol, pins, fold, index):
    require(ledger["status"] == "passed" and ledger["mode"] == "research", "failed or smoke run")
    search = protocol["search"]
    trials = ledger["trials"]
    require(ledger["manifest_sha256"] == pins["manifest"] and ledger["fit"] == fold["fit"]
            and ledger["train"] == fold["train"], "wrong dataset")
    identity = ledger["validation"]
    require(identity["fold"] == index and identity["protocol_sha256"] == pins["protocol"]
            and identity["split"] == "validation" and identity["bars_sha256"] == fold["validation"]["bars_sha256"]
            and identity["features_sha256"] == fold["validation"]["features_sha256"], "wrong validation data")
    require([(t["algorithm"], t["seed"]) for t in trials] ==
            [(name, seed) for name in ALGORITHMS for seed in search["seeds"]], "trial roster mismatch")
    steps = search["steps_per_trial"]
    for t in trials:
        require([p["step"] for p in t["curve"]] == [steps // 2, steps], "checkpoint schedule mismatch")
    selected = {}
    for name in ALGORITHMS:
        choice = select([t for t in trials if t["algorithm"] == name])
        require(choice and ledger["selection"][name] == choice, "failed seed or changed selection")
        selected[name] = choice["step"]
    return selected


def historical(args, plan, pins, report):
    import torch
    from apps.agents.lab_rl_data import HOUR, load_valuation_only, utc
    from stable_baselines3 import A2C, DQN, PPO

    from .dca_env import QbtDcaEnv
    from .training_backend import policy_hash, validate

    torch.set_num_threads(1)
    torch.use_deterministic_algorithms(True)
    backends = dict(zip(ALGORITHMS, (PPO, A2C, DQN), strict=True))
    manifest = load_json(verified(args.build / "manifest.json", pins["manifest"]).decode())
    require(manifest["protocol_sha256"] == pins["protocol"]
            and manifest["provenance"]["bars_sha256"] == plan["bars_sha256"], "wrong manifest")
    valuation_only = load_valuation_only(plan, manifest, args.build)
    synthetic = manifest["provenance"]["source"]["venue"] == "synthetic"
    folders = list(zip(plan["folds"], manifest["folds"], pins["ledgers"], strict=True))
    # Verify all selections before reading any scoring prices.
    for i, (_, fold, sha) in enumerate(folders):
        ledger = load_json(verified(args.models / f"fold-{i}/ledger.json", sha).decode())
        report["attempts"].append(ledger["trials"])
        report["selections"].append(locked(ledger, plan, pins, fold, i))
    for i, (bounds, fold, _) in enumerate(folders):
        entry = fold["test"]
        source = args.build / f"fold-{i}/test"
        require(entry["start"] == bounds["test_start"] and entry["end_exclusive"] == bounds["test_end"],
                "test boundaries differ")
        with tempfile.TemporaryDirectory() as tmp:
            for key in ("bars", "features"):
                raw = verified(source / f"{key}.csv", entry[f"{key}_sha256"])
                (Path(tmp) / f"{key}.csv").write_bytes(raw)
            env = QbtDcaEnv.from_csv(Path(tmp) / "bars.csv", Path(tmp) / "features.csv", plan["lab"],
                                     valuation_only=valuation_only)

        require(env._bars[0].time == entry["start"] and utc(env._bars[-1].timestamp + HOUR) == entry["end_exclusive"],
                "unexpected test content")
        streams = {name: [] for name in ALGORITHMS}
        for trial in report["attempts"][i]:
            name, seed = trial["algorithm"], trial["seed"]
            step = report["selections"][i][name]
            point = next(p for p in trial["curve"] if p["step"] == step)
            path = args.models / f"fold-{i}" / name / str(seed) / str(step) / "policy.zip"
            # Load only trusted, independently pinned local training outputs.
            model = backends[name].load(io.BytesIO(verified(path, point["checkpoint_sha256"])), device="cpu")
            require(policy_hash(model) == point["policy_sha256"], "wrong policy weights")
            rows, _ = validate(model, env)
            streams[name].append([r["proposal"] for r in rows])
        result = panel(env._bars, entry["bars_sha256"], plan["lab"], streams, valuation_only=valuation_only)
        result.update(fold=i, inputs=entry, raw_proposals=streams)
        no_cost = dict(plan["lab"], fee_fraction="0", slippage_fraction="0")
        result["zero_execution_cost"] = panel(
            env._bars, entry["bars_sha256"], no_cost, streams, valuation_only=valuation_only
        )["arms"]
        for name in ALGORITHMS:
            arm = result["arms"][name]
            estimates = pins.get("cpu_usd", {}).get(str(i), {}).get(name, {})
            inference, training = estimates.get("inference"), estimates.get("amortized_training")
            arm["costs"] = costs([], inference, training, arm["gross_vs_dca_usd"])
            arm["estimated_net_vs_dca_usd"] = (
                arm["gross_vs_dca_usd"] - inference - training if None not in (training, inference) else None
            )
        report["folds"].append(result)
    report["aggregate"] = aggregate(report["folds"])
    report["status"] = "synthetic" if synthetic else "historical"
    if synthetic:
        report["blockers"].append("synthetic run only; no eligible authorized historical data supplied")
        for interval in report["aggregate"]["intervals"].values():
            interval["verdict"] = "inconclusive"


def matched(folder, sha, plan, estimates):
    coverage = load_json(verified(folder / "coverage.json", sha).decode())
    require(coverage["version"] == "qbt-rl-pair-v1" and coverage["pins"]["protocol_sha256"] == protocol_digest(plan),
            "wrong matched evidence")
    bars, fingerprint = read_bars(folder / "bars.csv")
    require(fingerprint == coverage["files"]["bars.csv"], "wrong matched prices")
    rows = coverage["observations"]
    require([r["timestamp"] for r in rows] == [b.time for b in bars], "mismatched observations")
    name = coverage["rl"]["algorithm"]
    streams = {name: [[r["rl"] for r in rows]], "llm": [[r["llm"] for r in rows]]}
    result = panel(bars, fingerprint, plan["lab"], streams)
    gross = result["arms"][name]["final_equity"] - result["arms"]["llm"]["final_equity"]
    receipts = [float(Decimal(r["reported_cost_usd"])) if r.get("reported_cost_usd") is not None else None
                for r in rows]
    result.update(status="diagnostic-only", exclusions=coverage["exclusions"], rl=coverage["rl"], llm=coverage["llm"],
                  gross_vs_llm_usd=gross,
                  costs=costs(receipts, estimates.get("inference"), estimates.get("amortized_training"), gross))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("protocol", "pins", "build", "models", "out"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--matched", type=Path)
    args = parser.parse_args()
    args.out.mkdir(parents=True)
    report = {"version": "qbt-rl-score-v1", "status": "blocked", "attempts": [], "selections": [],
              "folds": [], "matched": {"status": "unavailable"}, "blockers": []}
    try:
        plan = load_json(args.protocol.read_text())
        pins = load_json(args.pins.read_text())
        require(protocol_digest(plan) == pins["protocol"], "wrong protocol")
        report["inputs"] = pins
        if args.matched:
            try:
                report["matched"] = matched(args.matched, pins["coverage"], plan, pins.get("matched_cpu_usd", {}))
            except (OSError, ValueError, KeyError, TypeError, ArithmeticError, IndexError) as exc:
                report["matched"] = {"status": "excluded"}
                report["blockers"].append(f"matched panel excluded: {exc}")
        else:
            report["blockers"].append("no pinned matched forward bundle supplied")
        historical(args, plan, pins, report)
    except Exception as exc:
        report["blockers"].append(f"{type(exc).__name__}: {exc}")
    data = canonical(report)
    (args.out / "result.json").write_bytes(data)
    print(digest(data))
    if report["status"] == "blocked":
        parser.exit(2, report["blockers"][-1] + "\n")


if __name__ == "__main__":
    main()
