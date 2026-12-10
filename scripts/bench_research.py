"""Measure reproducible QBT research workloads using an existing release CLI."""

import argparse
import csv
import hashlib
import json
import math
import os
import platform
import statistics
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from bench import QBT, command_output, cpu_model, run_timed, total_ram_kib
from gen_fixture import START, generate

SEARCH_LOOKBACKS = list(range(10, 110, 10))
SEARCH_THRESHOLDS = [value / 1000 for value in range(0, 20, 2)]
SEARCH_TRIALS = len(SEARCH_LOOKBACKS) * len(SEARCH_THRESHOLDS)
FIFO_CYCLE_BARS = 12
MIN_PARTIAL_SELLS_PER_CYCLE = 2
EXECUTION = {"model": "volume_capped", "version": 3, "participation": 0.5,
             "remainder": {"policy": "carry", "max_bars": 4}}


def sha256(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def json_bytes(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode() + b"\n"


def write_json(path, value):
    path.write_bytes(json_bytes(value))
    return str(path)


def sell_fixture(path, bars):
    # Three entry signals, eight exit signals, one neutral bar. At the open,
    # high-volume entries fill one unit each; exits have only half a unit
    # available. The next-open delay places the last entry at the final high-volume open.
    # Run an entire cycle repeatedly to stress lot creation and FIFO depletion.
    with path.open("w", newline="", encoding="ascii") as stream:
        writer = csv.writer(stream, lineterminator="\n")
        writer.writerow(("timestamp", "open", "high", "low", "close", "volume"))
        for index in range(bars):
            phase = index % FIFO_CYCLE_BARS
            close = 101 if phase < 3 else 99 if phase < 11 else 100
            volume = 4 if phase <= 3 else 1
            timestamp = START + timedelta(hours=index)
            writer.writerow((timestamp.strftime("%Y-%m-%dT%H:%M:%SZ"),
                             100, max(100, close), min(100, close), close, volume))


def condition(op):
    return {"op": op, "left": {"op": "field", "field": "close"},
            "right": {"op": "field", "field": "open"}}


@dataclass(frozen=True)
class Case:
    name: str
    args: tuple
    files: tuple
    bar_visits: int
    trials: int | None = None


def workloads(work, bars, portfolio_bars, legs, seed):
    data = work / "inputs"
    data.mkdir()
    history = data / "history.csv"
    generate(bars, seed, history)
    thin = data / "thin.csv"
    sell_fixture(thin, bars)
    rule = write_json(data / "fifo-rule.json", {
        "schema": "qbt.rule/1", "name": "BenchmarkFIFO", "revision": 1,
        "position": "accumulate",
        "entry": {"when": condition("gt"), "amount": 100},
        "exit": {"when": condition("lt")},
    })
    leg_defs, inputs = [], []
    for index in range(legs):
        symbol = f"ASSET{index:02}"
        path = data / f"{symbol}.csv"
        generate(portfolio_bars, seed + index + 1, path)
        inputs += ["--input", f"{symbol}={path}"]
        leg_defs.append({"symbol": symbol, "quote_currency": "USD",
                         "strategy": {"DCA": {"interval_hours": 24, "amount": 100}}})
    portfolio = write_json(data / "portfolio.json", {
        "version": 2, "legs": leg_defs,
        "config": {"initial_capital": 1_000_000, "trading_fee": 0.001,
                   "slippage": 0.0005, "risk_free_rate": 0.03},
    })
    search = write_json(data / "search.json", {
        "version": 1, "strategy": "MomentumSMA",
        "space": [{"id": "lookback", "values": SEARCH_LOOKBACKS},
                  {"id": "buy_threshold", "values": SEARCH_THRESHOLDS}],
        "method": {"grid": {}},
        "objective": {"metric": "sharpe_ratio", "direction": "maximize"},
    })
    report = ("--output", "report.html", "--summary", "summary.json",
              "--ledger", "orders.csv", "--equity", "equity.json")
    artifacts = ("report.html", "summary.json", "orders.csv", "equity.json")
    cases = [
        Case("load_history", ("inspect-dataset", "--input", history), (), bars),
        Case("long_history", ("run", "--strategy", "MomentumSMA", "--input", history,
                              *report), artifacts, bars),
        Case("fifo_partial_sells", ("run", "--strategy", f"@{rule}", "--input", thin,
                                    "--execution", json_bytes(EXECUTION).decode().strip(),
                                    "--fee", "0", "--slippage", "0", *report), artifacts, bars),
        Case("wide_portfolio", ("portfolio", "--spec", portfolio, *inputs,
                                *report), artifacts, portfolio_bars * legs),
        Case("search", ("search", "--spec", search, "--input", history,
                        "--output", "search.json"), ("search.json",),
             bars * SEARCH_TRIALS, SEARCH_TRIALS),
    ]
    return cases, {p.name: sha256(p) for p in sorted(data.iterdir())}


def outputs(case, path, stdout):
    hashes = {name: sha256(path / name) for name in case.files}
    if not hashes:
        hashes["stdout"] = hashlib.sha256(stdout).hexdigest()
    semantic = dict(hashes)
    evidence = {}
    if case.trials:
        result = json.loads((path / "search.json").read_bytes())
        if (len(result["trials"]) != case.trials or result["best"] is None
                or any(row["error"] is not None or row["metrics"] is None for row in result["trials"])):
            raise ValueError(f"{case.name}: incomplete grid or no ranked trial")
        # This one field intentionally varies with the executable, even when
        # all results are identical. Keep the unmodified byte hash separately.
        evidence["search_executable_xxh3_128"] = result.pop("executable_xxh3_128")
        semantic["search.json"] = hashlib.sha256(json_bytes(result)).hexdigest()
        evidence["trials"] = case.trials
    if case.name == "fifo_partial_sells":
        with (path / "orders.csv").open(newline="", encoding="utf-8") as file:
            sells = sum(r["side"] == "sell" and r["status"] == "partial"
                        for r in csv.DictReader(file))
        # Whole cycles reliably produce two partial sell rows on the reference
        # model. Ignore remaining bars because the final signal executes next bar.
        minimum_sells = (case.bar_visits // FIFO_CYCLE_BARS) * MIN_PARTIAL_SELLS_PER_CYCLE
        if sells < minimum_sells:
            raise ValueError(f"{case.name}: expected at least {minimum_sells} partial sells, saw {sells}")
        evidence.update(partial_sell_rows=sells, minimum_partial_sell_rows=minimum_sells)
    return hashes, semantic, evidence


def summarize(seconds):
    ordered = sorted(seconds)
    median = statistics.median(ordered)
    return {"samples": seconds, "median": median,
            "p95_nearest_rank": ordered[math.ceil(0.95 * len(ordered)) - 1],
            "min": ordered[0], "max": ordered[-1],
            "spread_pct": 100 * (ordered[-1] - ordered[0]) / median if median else None}


def invoke(cmd, env, trialdir):
    run = run_timed(cmd, env, trialdir, cwd=trialdir)
    if run["returncode"] != 0:
        tail = "\n".join(run["stderr"].splitlines()[-10:])
        raise RuntimeError(f"{cmd[1]} exited {run['returncode']}: {tail}")
    return run


def measure(case, qbt, work, workers, repeats):
    cmd = (qbt, *case.args)
    if case.trials:
        cmd += ("--workers", workers)
    env = {**os.environ, "RAYON_NUM_THREADS": str(workers), "RUST_LOG": "off"}
    env.pop("QBT_PROGRESS_FILE", None)
    reference = None
    samples, rss, cpu, render = [], [], [], []
    for index in range(repeats + 1):
        with tempfile.TemporaryDirectory(prefix=f"{case.name}-", dir=work) as directory:
            path = Path(directory)
            run = invoke(cmd, env, path)
            observed = outputs(case, path, run["stdout"])
            if case.trials:
                report = invoke((qbt, "search-report", "--input", "search.json",
                                 "--output", "search.html"), env, path)
                report_hash = sha256(path / "search.html")
                observed[0]["search.html"] = report_hash
                observed[1]["search.html"] = report_hash
            if reference is None:
                reference = observed
                continue
            if reference != observed:
                raise ValueError(f"{case.name}: output changed between warm-up and repeat {index}")
            samples.append(run["seconds"])
            rss.append(run["peak"])
            cpu.append(run["cpu_seconds"])
            if case.trials:
                render.append(report["seconds"])
    hashes, semantic, evidence = reference
    return {
        "id": case.name, "workers": workers, "estimated_input_bar_visits": case.bar_visits,
        "argv": [str(arg).replace(str(work / "inputs") + os.sep, "inputs/") for arg in cmd[1:]],
        "wall_seconds": summarize(samples), "process_cpu_seconds": cpu, "peak_rss_kib": rss,
        "process_cpu_seconds_per_1k_input_bar_visits": [
            None if value is None else value * 1000 / case.bar_visits for value in cpu],
        "process_cpu_seconds_per_trial": [
            None if value is None else value / case.trials for value in cpu
        ] if case.trials else None,
        "search_report_wall_seconds": summarize(render) if render else None,
        "artifact_sha256": hashes, "semantic_sha256": semantic, "evidence": evidence,
    }


def parity(previous, present):
    if previous["version"] != present["version"]:
        raise ValueError("benchmark reports have different schema versions")
    for field in ("fixture_sha256", "workload"):
        if previous["metadata"][field] != present["metadata"][field]:
            raise ValueError(f"cannot compare different {field}")
    old = {(case["id"], case["workers"]): case["semantic_sha256"] for case in previous["cases"]}
    new = {(case["id"], case["workers"]): case["semantic_sha256"] for case in present["cases"]}
    if old.keys() != new.keys():
        raise ValueError("benchmark reports have different scenarios or worker counts")
    return [f"{name}/{workers}" for name, workers in sorted(old) if old[name, workers] != new[name, workers]]


def available_cpus():
    return len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else os.cpu_count()


def linux_cpu_quota():
    # cgroup v2 roots commonly expose the CPU quota even when os.cpu_count()
    # shows the host's CPUs. Leave it unmeasured on other layouts.
    try:
        return Path("/sys/fs/cgroup/cpu.max").read_text().strip()
    except OSError:
        return None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--qbt", type=Path, default=QBT)
    parser.add_argument("--bars", type=int, default=100_000)
    parser.add_argument("--portfolio-bars", type=int, default=25_000)
    parser.add_argument("--legs", type=int, default=20)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--workers", type=int, nargs="+", default=[1, 4])
    parser.add_argument("--repeats", type=int, default=20)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--compare-to", type=Path)
    args = parser.parse_args()
    if not 120 <= args.bars <= 1_000_000 or not 24 <= args.portfolio_bars <= 100_000:
        parser.error("--bars must be 120–1000000; --portfolio-bars must be 24–100000")
    if not 2 <= args.legs <= 20 or not 1 <= args.repeats <= 100:
        parser.error("--legs must be 2–20; --repeats must be 1–100")
    if not all(1 <= n <= 256 for n in args.workers) or len(set(args.workers)) != len(args.workers):
        parser.error("--workers requires distinct values in 1–256")
    qbt = args.qbt.resolve()
    if not qbt.is_file():
        parser.error(f"CLI not found: {qbt}; build cargo build --release --locked first")
    if args.out.exists():
        parser.error("--out must be a new file")
    build_sha = sha256(qbt)
    started = datetime.now(timezone.utc)
    with tempfile.TemporaryDirectory(prefix="qbt-research-") as directory:
        work = Path(directory)
        start = time.perf_counter()
        cases, hashes = workloads(work, args.bars, args.portfolio_bars, args.legs, args.seed)
        preparation_seconds = time.perf_counter() - start
        try:
            readings = [measure(case, qbt, work, workers, args.repeats)
                        for workers in args.workers for case in cases]
            # Do not silently bless different results at a different worker count.
            for case in cases:
                versions = [r["semantic_sha256"] for r in readings if r["id"] == case.name]
                if any(version != versions[0] for version in versions[1:]):
                    raise ValueError(f"{case.name}: output changed with the worker count")
            if sha256(qbt) != build_sha:
                raise ValueError("CLI binary changed during measurement")
        except (OSError, RuntimeError, ValueError) as exc:
            parser.exit(1, f"benchmark error: {exc}\n")
    result = {
        "version": 1,
        "metadata": {
            "utc": started.isoformat(timespec="seconds"),
            "harness_git_sha": command_output(["git", "rev-parse", "HEAD"]),
            "harness_git_dirty": bool(command_output(["git", "status", "--porcelain"])),
            "cli_sha256": build_sha, "cli_path": str(qbt),
            "platform": platform.platform(), "cpu": cpu_model(),
            "affinity_cpus": available_cpus(), "logical_cpus": os.cpu_count(),
            "linux_cpu_max": linux_cpu_quota(), "host_reported_ram_kib": total_ram_kib(),
            "python": platform.python_version(),
            "fixture_sha256": hashes, "fixture_preparation_seconds": preparation_seconds,
            "workload": {"bars": args.bars, "portfolio_bars_per_leg": args.portfolio_bars,
                         "legs": args.legs, "seed": args.seed, "search_trials": SEARCH_TRIALS},
            "repeats": args.repeats, "workers": args.workers,
        },
        "cases": readings,
    }
    mismatches = []
    if args.compare_to:
        try:
            mismatches = parity(json.loads(args.compare_to.read_bytes()), result)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            parser.error(f"--compare-to: {exc}")
        result["comparison"] = {"reference": str(args.compare_to), "mismatches": mismatches}
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with args.out.open("x", encoding="utf-8") as out:
        json.dump(result, out, indent=2, allow_nan=False)
        out.write("\n")
    for row in readings:
        wall = row["wall_seconds"]
        print(f"{row['id']:20s} {row['workers']:3}w  median {wall['median']:.4f}s  "
              f"p95 {wall['p95_nearest_rank']:.4f}s")
    if mismatches:
        parser.exit(1, f"artifact parity failed ({', '.join(mismatches)}); wrote {args.out}\n")
    print(f"Wrote {args.out}")


if __name__ == "__main__":
    main()
