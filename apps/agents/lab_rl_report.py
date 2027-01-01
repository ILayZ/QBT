"""Reproduce the synthetic #471 benchmark from frozen proposals without ML dependencies."""

import argparse
import runpy
import tempfile
from fractions import Fraction
from pathlib import Path

from .lab_prereg import canonical, digest, hex_digest
from .lab_rl_data import build
from .lab_rl_protocol import protocol_digest
from .lab_rl_score import ALGORITHMS, aggregate, costs, panel
from .paper import load_json, read_bars

EXAMPLES = Path(__file__).parent / "examples" / "agent-lab"
FIXTURE = EXAMPLES / "rl-score-synthetic.json"
FIXTURE_SHA256 = "9b9b755ee764768cc3aee59652f8f8153b08f55d1ff0fff1afcac01d1e03d0ad"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def verify_trials(trials, selection, plan):
    seeds = plan["search"]["seeds"]
    steps = plan["search"]["steps_per_trial"]
    require([(t["algorithm"], t["seed"]) for t in trials] ==
            [(name, seed) for name in ALGORITHMS for seed in seeds], "trial roster mismatch")
    for trial in trials:
        require(trial["status"] == "passed", "failed trial")
        require([p["step"] for p in trial["curve"]] == [steps // 2, steps], "checkpoint schedule mismatch")
        for point in trial["curve"]:
            require(all(hex_digest(point[key]) for key in
                        ("checkpoint_sha256", "policy_sha256", "proposals_sha256")), "invalid policy hash")
    for name in ALGORITHMS:
        curves = [t["curve"] for t in trials if t["algorithm"] == name]
        means = {points[0]["step"]: sum(Fraction(p["validation_btc_per_usd"]) for p in points) / len(points)
                 for points in zip(*curves, strict=True)}
        step = max(means, key=lambda s: (means[s], -s))
        require(selection[name] == step, "selection mismatch")


def replay(document, plan, manifest, build_dir):
    """Check fold identities and recompute all account and aggregate metrics."""
    require(document["status"] == "synthetic" and document["version"] == "qbt-rl-score-v1", "not synthetic")
    require(manifest["provenance"]["source"]["venue"] == "synthetic", "not synthetic data")
    require(document["inputs"]["protocol"] == protocol_digest(plan), "protocol mismatch")
    require(document["inputs"]["manifest"] == digest(canonical(manifest)), "manifest mismatch")
    require(len(document["folds"]) == len(manifest["folds"]) == len(plan["folds"])
            == len(document["attempts"]) == len(document["selections"])
            == len(document["inputs"]["ledgers"]), "fold count mismatch")
    results = []
    for i, (fold, entry, bounds) in enumerate(zip(document["folds"], manifest["folds"], plan["folds"], strict=True)):
        require(fold["fold"] == i and fold["inputs"] == entry["test"], "fold identity mismatch")
        require(entry["test"]["start"] == bounds["test_start"] and
                entry["test"]["end_exclusive"] == bounds["test_end"], "fold boundaries mismatch")
        verify_trials(document["attempts"][i], document["selections"][i], plan)
        bars, sha = read_bars(build_dir / f"fold-{i}" / "test" / "bars.csv")
        require(sha == entry["test"]["bars_sha256"], "fold bars mismatch")
        streams = fold["raw_proposals"]
        require(set(streams) == set(ALGORITHMS) and all(len(streams[n]) == len(plan["search"]["seeds"])
                                                       for n in ALGORITHMS), "proposal roster mismatch")
        result = panel(bars, sha, plan["lab"], streams)
        for name in ALGORITHMS:
            arm = result["arms"][name]
            arm["costs"] = costs([], None, None, arm["gross_vs_dca_usd"])
            arm["estimated_net_vs_dca_usd"] = None
        for key in ("arms", "tranches", "mark_usd"):
            require(result[key] == fold[key], f"fold {i} {key} mismatch")
        zero = dict(plan["lab"], fee_fraction="0", slippage_fraction="0")
        require(panel(bars, sha, zero, streams)["arms"] == fold["zero_execution_cost"],
                f"fold {i} cost sensitivity mismatch")
        results.append(result)
    summary = aggregate(results)
    # #471 suppresses all synthetic verdicts even when an interval could be computed.
    for interval in summary["intervals"].values():
        interval["verdict"] = "inconclusive"
    require(summary == document["aggregate"], "aggregate mismatch")
    return summary


def generate(out, fixture=FIXTURE):
    raw = fixture.read_bytes()
    require(digest(raw) == FIXTURE_SHA256, "frozen fixture digest mismatch")
    document = load_json(raw.decode())
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        demo = root / "demo"
        runpy.run_path(str(EXAMPLES / "make_rl_history.py"))["generate"](demo)
        plan = load_json((demo / "plan.json").read_text())
        plan["search"]["steps_per_trial"] = 32
        manifest = build((demo / "bars.csv").read_bytes(), load_json((demo / "source.json").read_text()),
                         root / "build", plan, protocol_digest(plan))
        summary = replay(document, plan, manifest, root / "build")
    report = {
        "version": "qbt-rl-report-v1",
        "evidence": {"synthetic": "replayed", "historical": "unavailable", "matched": "unavailable"},
        "sources": {"score": FIXTURE_SHA256, "protocol": document["inputs"]["protocol"],
                    "manifest": document["inputs"]["manifest"], "ledgers": document["inputs"]["ledgers"]},
        "research_question": "Do locked RL policies improve BTC per contributed USD over DCA after execution costs?",
        "clock": plan["clock"], "search": plan["search"], "analysis": plan["analysis"],
        "folds": [{k: f[k] for k in ("fold", "inputs", "mark_usd", "arms", "zero_execution_cost")}
                  for f in document["folds"]],
        "aggregate": summary, "selections": document["selections"],
        "attempts": [{"fold": i, "count": len(t), "invalid": sum(x["status"] != "passed" for x in t)}
                     for i, t in enumerate(document["attempts"])],
        "decision": {"threshold_bps": plan["analysis"]["minimum_relative_bps"],
                     "exceeded": [], "llm_comparison": "inconclusive", "promotion": "unchanged"},
        "limitations": ["Synthetic data and short folds cannot establish market performance.",
                        "No authorized historical or matched LLM evidence supplied.",
                        "Policy hashes are pinned as fixture records; model weights are not present for verification.",
                        "Operating costs and verified billing receipts are unknown."],
    }
    out.mkdir(parents=True, exist_ok=False)
    (out / "protocol.json").write_bytes(canonical(plan))
    (out / "manifest.json").write_bytes(canonical(manifest))
    (out / "report.json").write_bytes(canonical(report))
    return digest(canonical(report))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True, help="new output directory")
    parser.add_argument("--fixture", type=Path, default=FIXTURE)
    args = parser.parse_args()
    try:
        print(generate(args.out, args.fixture))
    except (OSError, ValueError, KeyError, TypeError, ArithmeticError) as exc:
        parser.exit(2, f"{exc}\n")


if __name__ == "__main__":
    main()
