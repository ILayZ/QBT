"""Benchmark QBT scenarios separately and write pinned JSON results."""

import argparse
import hashlib
import json
import os
import platform
import statistics
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from gen_fixture import generate  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
EXE = ".exe" if os.name == "nt" else ""
QBT = REPO / "target" / "release" / f"qbt{EXE}"
INDICATORS = REPO / "target" / "release" / "examples" / f"bench_indicators{EXE}"
POSIX_RSS = sys.platform in ("linux", "darwin")


def command_output(cmd):
    return subprocess.run(cmd, cwd=REPO, capture_output=True, text=True, check=True).stdout.strip()


def cpu_model():
    try:
        for line in Path("/proc/cpuinfo").read_text().splitlines():
            if line.startswith("model name"):
                return line.split(":", 1)[1].strip()
    except OSError:
        pass
    return platform.processor() or None


def total_ram_kib():
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemTotal:"):
                return int(line.split()[1])
    except OSError:
        pass
    return None


def run_timed(cmd, env, work, *, cwd=REPO):
    stdout_path, stderr_path = work / "stdout.txt", work / "stderr.txt"
    argv = [str(c) for c in cmd]
    if POSIX_RSS:
        # wait4 can include RSS inherited before exec. Measure from a fresh,
        # small interpreter rather than inheriting the fixture generator's RSS.
        probe = Path(__file__).with_name("bench_probe.py").resolve()
        result = subprocess.run(
            [sys.executable, "-I", "-S", str(probe), str(stdout_path), str(stderr_path), *argv],
            cwd=cwd, env=env, capture_output=True, check=True,
        )
        result = json.loads(result.stdout)
    else:
        with stdout_path.open("wb") as out, stderr_path.open("wb") as err:
            start = time.perf_counter()
            proc = subprocess.run(argv, cwd=cwd, env=env, stdout=out, stderr=err)
            seconds = time.perf_counter() - start
        result = {"returncode": proc.returncode, "seconds": seconds, "peak": None,
                  "cpu_seconds": None}
    return {**result, "stdout": stdout_path.read_bytes(),
            "stderr": stderr_path.read_text(errors="replace")}


def trial(scenario, env, work):
    cmd = scenario["cmd"]
    primary = scenario["primary"]
    if scenario["id"] == "search":
        primary = Path(tempfile.mkdtemp(prefix="search-", dir=work)) / "results.json"
        cmd = [*cmd, "--output", primary, "--workers", env["RAYON_NUM_THREADS"]]
    run = run_timed(cmd, env, work)
    if run["returncode"] != 0:
        lines = run["stderr"].strip().splitlines() or [f"exit {run['returncode']}"]
        return {"error": lines[-1]}
    if scenario["id"] == "indicators":
        rows = [json.loads(line) for line in run["stdout"].decode().splitlines() if line.strip()]
        digest = "\n".join(f"{row['indicator']}:{row['checksum']}" for row in rows)
        return {
            "seconds": sum(row["seconds"][0] for row in rows),
            "peak": None,
            "checksum": hashlib.sha256(digest.encode()).hexdigest(),
        }
    data = primary.read_bytes() if primary else run["stdout"]
    return {
        "seconds": run["seconds"],
        "peak": run["peak"],
        "checksum": hashlib.sha256(data).hexdigest(),
    }


def scenarios(fixture, work, search_spec):
    def out(name):
        return work / name

    return [
        {"id": "load", "cmd": [QBT, "inspect-dataset", "--input", fixture], "primary": None},
        {"id": "indicators", "cmd": [INDICATORS, fixture, 1], "primary": None},
        {
            "id": "single",
            "cmd": [QBT, "run", "--strategy", "MomentumSMA", "--input", fixture,
                    "--output", out("single.html"), "--summary", out("single.json")],
            "primary": out("single.json"),
        },
        {
            "id": "comparison",
            "cmd": [QBT, "run", "--strategy", "all", "--input", fixture,
                    "--output", out("comparison.html"), "--summary", out("comparison.json")],
            "primary": out("comparison.json"),
        },
        {
            "id": "walk_forward",
            "cmd": [QBT, "walk-forward", "--input", fixture, "--train", 1, "--test", 1,
                    "--step", 1, "--output", out("walk_forward.html"),
                    "--summary", out("walk_forward.json")],
            "primary": out("walk_forward.json"),
        },
        {
            "id": "search",
            "cmd": [QBT, "search", "--input", fixture, "--spec", search_spec],
            "primary": None,
            "unmeasured": None if search_spec else "qbt search not available in this build",
        },
    ]


def measure(scenario, workers, repeats, work):
    base = {"id": scenario["id"], "workers": workers}
    if scenario.get("unmeasured"):
        return {**base, "status": "unmeasured", "reason": scenario["unmeasured"]}
    env = {**os.environ, "RAYON_NUM_THREADS": str(workers)}
    warmup = trial(scenario, env, work)
    if "error" in warmup:
        return {**base, "status": "failed", "reason": warmup["error"]}
    results = [trial(scenario, env, work) for _ in range(repeats)]
    errors = [r["error"] for r in results if "error" in r]
    if errors:
        return {**base, "status": "failed", "reason": errors[0]}
    seconds = [round(r["seconds"], 6) for r in results]
    median = statistics.median(seconds)
    spread = (max(seconds) - min(seconds)) / median * 100 if median > 0 else 0.0
    checksums = {r["checksum"] for r in results}
    return {
        **base,
        "status": "ok" if len(checksums) == 1 else "nondeterministic",
        "seconds": seconds,
        "median": median,
        "min": min(seconds),
        "max": max(seconds),
        "spread_pct": round(spread, 2),
        "peak_rss_kib": [r["peak"] for r in results],
        "checksum": results[0]["checksum"],
    }


def markdown(results):
    lines = [
        "| Scenario | Workers | Status | Median s | Min s | Max s | Spread % | Peak RSS KiB (median) | Checksum |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for r in results:
        if "median" not in r:
            lines.append(f"| {r['id']} | {r['workers']} | {r['status']}: {r['reason']} |  |  |  |  |  |  |")
            continue
        peaks = [p for p in r["peak_rss_kib"] if p is not None]
        peak = str(int(statistics.median(peaks))) if peaks else "n/a"
        lines.append(
            f"| {r['id']} | {r['workers']} | {r['status']} | {r['median']} | {r['min']} | "
            f"{r['max']} | {r['spread_pct']} | {peak} | {r['checksum'][:12]} |"
        )
    return "\n".join(lines)


def search_present():
    if not QBT.exists():
        return False
    return subprocess.run([str(QBT), "search", "--help"], capture_output=True).returncode == 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bars", type=int, default=100000)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--repeats", type=int, default=5)
    parser.add_argument("--workers", default="1,4")
    parser.add_argument("--out", type=Path, default=REPO / "bench-results")
    args = parser.parse_args()
    workers = [int(w) for w in args.workers.split(",") if w.strip()]
    if args.repeats < 1 or not workers or min(workers) < 1:
        parser.error("--repeats and --workers must be positive")

    git_sha = command_output(["git", "rev-parse", "HEAD"])
    short_sha = command_output(["git", "rev-parse", "--short", "HEAD"])
    git_dirty = bool(command_output(["git", "status", "--porcelain"]))

    for cmd in (["cargo", "build", "--release", "--locked"],
                ["cargo", "build", "--release", "--locked", "-p", "qbt-engine", "--example", "bench_indicators"]):
        subprocess.run(cmd, cwd=REPO, check=True)

    now = datetime.now(timezone.utc)
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        fixture = work / "fixture.csv"
        fixture_sha = generate(args.bars, args.seed, fixture)
        search_spec = None
        if search_present():
            search_spec = work / "search-spec.json"
            search_spec.write_text(json.dumps({
                "version": 1,
                "strategy": "MomentumSMA",
                "space": [
                    {"id": "lookback", "values": [10, 20, 30, 40]},
                    {"id": "buy_threshold", "values": [0.0, 0.005, 0.01, 0.015, 0.02]},
                ],
                "method": {"grid": {}},
                "objective": {"metric": "sharpe_ratio", "direction": "maximize"},
            }), encoding="utf-8")
        results = []
        for w in workers:
            for scenario in scenarios(fixture, work, search_spec):
                results.append(measure(scenario, w, args.repeats, work))

    metadata = {
        "utc": now.isoformat(timespec="seconds"),
        "git_sha": git_sha,
        "git_dirty": git_dirty,
        "rustc": command_output(["rustc", "-V"]),
        "cargo": command_output(["cargo", "-V"]),
        "build": "cargo build --release --locked",
        "os": f"{platform.system()} {platform.release()}",
        "machine": platform.machine(),
        "cpu": cpu_model(),
        "logical_cpus": os.cpu_count(),
        "total_ram_kib": total_ram_kib(),
        "peak_memory": "ru_maxrss" if POSIX_RSS else f"unmeasured on {platform.system()}",
        "bars": args.bars,
        "seed": args.seed,
        "repeats": args.repeats,
        "workers": workers,
        "fixture_sha256": fixture_sha,
    }
    args.out.mkdir(parents=True, exist_ok=True)
    path = args.out / f"{now:%Y-%m-%d}-{short_sha}.json"
    path.write_text(json.dumps({"metadata": metadata, "scenarios": results}, indent=2) + "\n")
    print(markdown(results))
    print(f"\nWrote {path}")


if __name__ == "__main__":
    main()
