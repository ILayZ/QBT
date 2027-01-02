"""One bounded offline fold, using only training and validation snapshots."""

import argparse
import importlib.metadata
import os
import resource
import signal
import subprocess
import sys
import tempfile
import time
from fractions import Fraction
from pathlib import Path

from apps.agents.lab_prereg import canonical, digest, timestamp
from apps.agents.lab_rl_data import FEATURES, HOUR, load_valuation_only
from apps.agents.lab_rl_protocol import protocol_digest
from apps.agents.paper import load_json

from .smoke import REVISION, stage

DEMO = "ae751263977138da3cd952ea874ec4bbd56bb72249401f9e177031690ba3b036"


def verified(path, expected):
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"expected regular file: {path.name}")
    contents = path.read_bytes()
    if digest(contents) != expected:
        raise ValueError(f"digest mismatch: {path.name}")
    return contents


def inputs(args, scratch):
    from .dca_env import QbtDcaEnv

    plan = load_json(args.protocol.read_text(encoding="utf-8"))
    if protocol_digest(plan) != args.protocol_sha256:
        raise ValueError("protocol digest mismatch")
    root = args.build
    manifest = load_json(verified(root / "manifest.json", args.manifest_sha256).decode("utf-8"))
    provenance = manifest["provenance"]
    if (
        root.is_symlink()
        or manifest["protocol_sha256"] != args.protocol_sha256
        or provenance["bars_sha256"] != plan["bars_sha256"]
        or provenance["source"]["symbol"] != plan["lab"]["symbol"]
        or manifest["features"] != FEATURES or manifest["warmup_rows"] != 24
        or len(manifest["folds"]) != len(plan["folds"])
        or not 0 <= args.fold < len(plan["folds"])
    ):
        raise ValueError("dataset does not match frozen benchmark")
    valuation_only = load_valuation_only(plan, manifest, root)
    if args.smoke and (args.protocol_sha256 != DEMO or provenance["source"]["venue"] != "synthetic"):
        raise ValueError("smoke requires the synthetic demo")
    fold = manifest["folds"][args.fold]
    bounds = plan["folds"][args.fold]
    if fold["fit"]["n"] != fold["train"]["rows"] or not 168 < fold["fit"]["n"] <= 200_000:
        raise ValueError("unsupported training length")
    source = root / f"fold-{args.fold}"
    if source.is_symlink():
        raise ValueError("invalid fold path")
    data = {}
    for split, end in (("train", "validation_start"), ("validation", "test_start")):
        entry = fold[split]
        start_time = bounds[f"{split}_start"]
        if (
            entry["start"] != start_time or entry["end_exclusive"] != bounds[end]
            or entry["rows"] != (timestamp(bounds[end]) - timestamp(start_time)) // HOUR
            or (source / split).is_symlink()
        ):
            raise ValueError(f"{split} boundaries do not match")
        folder = scratch / split
        folder.mkdir()
        for name in ("bars", "features"):
            raw = verified(source / split / f"{name}.csv", entry[f"{name}_sha256"])
            (folder / f"{name}.csv").write_bytes(raw)
        files = (folder / "bars.csv", folder / "features.csv", plan["lab"])
        episodes = (list(QbtDcaEnv.training_episodes(*files, valuation_only=valuation_only)) if split == "train"
                    else [QbtDcaEnv.from_csv(*files, valuation_only=valuation_only)])
        if (
            episodes[0]._bars[0].time != start_time
            or sum(len(e._bars) for e in episodes) != entry["rows"]
            or sum(len(e._schedule) for e in episodes) != entry["eligible_tranches"]
        ):
            raise ValueError(f"{split} content does not match")
        data[split] = episodes
    return plan, provenance["source"]["venue"], fold, data["train"], data["validation"][0]


def select(trials):
    """Choose one step per algorithm by exact mean over all registered seeds."""
    if not trials or any(t["status"] != "passed" for t in trials):
        return None
    scores = {}
    for points in zip(*(t["curve"] for t in trials), strict=True):
        step = points[0]["step"]
        if any(p["step"] != step for p in points):
            raise ValueError("inconsistent checkpoints")
        scores[step] = sum(Fraction(p["validation_btc_per_usd"]) for p in points) / len(points)
    choice = max(scores, key=lambda step: (scores[step], -step))
    return {"step": choice, "mean_validation_btc_per_usd": str(scores[choice])}


def write(out, report):
    tmp = out / "ledger.tmp"
    tmp.write_bytes(canonical(report))
    tmp.replace(out / "ledger.json")


def run(args, scratch, started):
    import torch

    from .dca_env import GAMMA, REWARD_SCALE
    from .training_backend import PARAMS, train

    if torch.version.cuda is not None:
        raise ValueError("CPU build required")
    torch.set_num_threads(1)
    torch.set_num_interop_threads(1)
    torch.use_deterministic_algorithms(True)
    plan, feed, fold, episodes, validation = inputs(args, scratch)
    search = plan["search"]
    seeds = search["seeds"][:1] if args.smoke else search["seeds"]
    steps = 32 if args.smoke else search["steps_per_trial"]
    if len(seeds) > 16 or steps % 16 or not 32 <= steps <= 1_000_000:
        raise ValueError("expected <=16 seeds and 32..1,000,000 steps divisible by 16")
    git = ["git", "-C", str(Path(__file__).resolve().parent)]
    sha = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()
    if subprocess.check_output([*git, "status", "--porcelain", "--", ".."]):
        raise ValueError("use a clean agents checkout")
    metadata = {
        "version": "qbt-rl-proposals-v1", "split": "validation", "fold": args.fold,
        "feed_id": feed, "symbol": plan["lab"]["symbol"], "protocol_sha256": args.protocol_sha256,
        "bars_sha256": fold["validation"]["bars_sha256"], "features_sha256": fold["validation"]["features_sha256"],
        "training_end_exclusive": fold["train"]["end_exclusive"],
    }
    trials = [
        {"algorithm": name, "seed": seed, "status": "pending", "curve": []}
        for name in search["algorithms"] for seed in seeds
    ]
    report = {
        "version": "qbt-rl-training-v1", "mode": "smoke" if args.smoke else "research",
        "status": "running", "git_sha": sha, "finrl_revision": REVISION,
        "dependencies": {d.name: d.version for d in importlib.metadata.distributions()},
        "python": sys.version, "manifest_sha256": args.manifest_sha256, "validation": metadata,
        "train": fold["train"], "fit": fold["fit"], "episode_lengths": [len(e._bars) for e in episodes],
        "parameters": PARAMS, "policy": "MlpPolicy", "gamma": GAMMA, "reward_scale": REWARD_SCALE,
        "threads": 1, "device": "cpu", "seconds_limit": args.seconds, "steps_per_trial": steps,
        "checkpoints": [steps // 2, steps], "trials": trials, "selection": {},
    }
    if args.resume_ledger_sha256:
        old = load_json(verified(args.out / "ledger.json", args.resume_ledger_sha256).decode())
        saved = old["trials"]
        identities = ("algorithm", "seed")
        if (
            not args.one_trial or old["status"] != "paused"
            or any(old[key] != value for key, value in report.items() if key not in {"status", "trials"})
            or [tuple(t[k] for k in identities) for t in saved] != [tuple(t[k] for k in identities) for t in trials]
        ):
            raise ValueError("resume ledger does not match the frozen run")
        pending = False
        for trial in saved:
            if trial["status"] == "pending" and not trial["curve"]:
                pending = True
                continue
            if pending or trial["status"] != "passed" or [p["step"] for p in trial["curve"]] != report["checkpoints"]:
                raise ValueError("resume ledger does not contain a complete trial prefix")
            root = args.out / trial["algorithm"] / str(trial["seed"])
            for point in trial["curve"]:
                checkpoint = root / str(point["step"])
                verified(checkpoint / "policy.zip", point["checkpoint_sha256"])
                verified(checkpoint / "proposals.json", point["proposals_sha256"])
        report["trials"] = trials = saved
    else:
        args.out.mkdir(mode=0o700, parents=True)
    write(args.out, report)
    for trial in trials:
        if trial["status"] == "passed":
            continue
        start = time.monotonic()
        name, seed = trial["algorithm"], trial["seed"]
        if start - started >= args.seconds:
            trial["status"] = "timeout"
            continue
        path = args.out / name / str(seed)
        path.mkdir(parents=True)
        trial["status"] = "running"
        write(args.out, report)
        try:
            train(episodes, validation, steps, dict(metadata, algorithm=name, seed=seed), path, trial["curve"])
            trial["status"] = "passed"
        except Exception as exc:
            trial["status"] = "failed"
            trial["error"] = f"{type(exc).__name__}: {exc}"
        trial["wall_seconds"] = round(time.monotonic() - start, 3)
        trial["process_peak_rss_mib"] = round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1)
        if args.one_trial and trial["status"] != "passed":
            report["status"] = "failed"
            write(args.out, report)
            return 1
        if args.one_trial and any(t["status"] == "pending" for t in trials):
            report["status"] = "paused"
            write(args.out, report)
            return 0
        write(args.out, report)
    report["selection"] = {
        name: select([t for t in trials if t["algorithm"] == name]) for name in search["algorithms"]
    }
    passed = all(report["selection"].values())
    report["status"] = "passed" if passed else "failed"
    report["wall_seconds"] = round(time.monotonic() - started, 3)
    write(args.out, report)
    return 0 if passed else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for key in ("protocol", "build", "archive", "out"):
        parser.add_argument("--" + key, type=Path, required=True)
    parser.add_argument("--protocol-sha256", required=True)
    parser.add_argument("--manifest-sha256", required=True)
    parser.add_argument("--fold", type=int, required=True)
    parser.add_argument("--one-trial", action="store_true", help="stop after one completed trial")
    parser.add_argument("--resume-ledger-sha256", help="verified paused ledger digest from the saved checkpoint")
    parser.add_argument("--seconds", type=int, required=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--smoke", action="store_true")
    mode.add_argument("--research", action="store_true")
    args = parser.parse_args()
    if args.resume_ledger_sha256 and not args.one_trial:
        parser.error("--resume-ledger-sha256 requires --one-trial")
    if not 1 <= args.seconds <= (300 if args.smoke else 7200):
        parser.error("wall limit must be positive and within the mode budget")
    for key in ("OMP_NUM_THREADS", "MKL_NUM_THREADS", "OPENBLAS_NUM_THREADS", "NUMEXPR_NUM_THREADS"):
        os.environ[key] = "1"

    def timeout(*_):
        raise TimeoutError("training wall limit reached")

    def offline(event, _):
        if event in {"socket.connect", "socket.getaddrinfo", "socket.sendto"}:
            raise RuntimeError(f"offline training: {event}")

    sys.addaudithook(offline)
    signal.signal(signal.SIGALRM, timeout)
    started = time.monotonic()
    signal.alarm(args.seconds)
    try:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stage(args.archive, root)
            sys.path.insert(0, tmp)
            return run(args, root, started)
    finally:
        signal.alarm(0)


if __name__ == "__main__":
    sys.exit(main())
