"""Fixed retrospective panels. This runner never evaluates arbitrary PR code on private inputs."""

import argparse
import hashlib
import json
import os
import platform
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
BASE = "da2db11ee0efff1e73a1222df2a6690b831d92d5"
TREE = "fa76445a02566c3ecbf81176d87098506fd13818"
PANELS = {
    "schedule": (
        "lab",
        11,
        [
            ("reset", "first = (-start_bar) % every", "first = 0"),
            ("offset", "first = (-start_bar) % every", "first = start_bar % every"),
            ("last", "last_possible + 1, every", "last_possible, every"),
            ("next", "last_possible = size - horizon - 2", "last_possible = size - horizon - 1"),
        ],
    ),
    "holdout": (
        "lab_gate",
        10,
        [
            ("gain", "if gain >= plan.advantage:", "if gain > plan.advantage:"),
            ("reduction", "if reduction >= plan.improvement and gain", "if reduction > plan.improvement and gain"),
            ("shortfall", "and gain >= -plan.shortfall:", "and gain > -plan.shortfall:"),
            ("sign", "and gain >= -plan.shortfall:", "and gain >= plan.shortfall:"),
        ],
    ),
    "budget": (
        "model_gateway",
        8,
        [
            (
                "input-rate",
                "self.input_token_cap * self.input_nano_usd_per_token",
                "self.input_token_cap * self.output_nano_usd_per_token",
            ),
            (
                "output-rate",
                "self.output_token_cap * self.output_nano_usd_per_token",
                "self.output_token_cap * self.input_nano_usd_per_token",
            ),
            (
                "input-cap",
                "self.input_token_cap * self.input_nano_usd_per_token",
                "self.output_token_cap * self.input_nano_usd_per_token",
            ),
            (
                "output-cap",
                "self.output_token_cap * self.output_nano_usd_per_token",
                "self.input_token_cap * self.output_nano_usd_per_token",
            ),
        ],
    ),
    "seed": (
        "lab_bootstrap",
        6,
        [
            ("zero", "0 <= seed <= SEED_MAX", "0 < seed <= SEED_MAX"),
            ("max", "0 <= seed <= SEED_MAX", "0 <= seed < SEED_MAX"),
            ("width", "SEED_MAX = 2**64 - 1", "SEED_MAX = 2**64"),
            ("bool", "type(seed) is not int", "not isinstance(seed, int)"),
        ],
    ),
}
UNIT = """import sys,io,json,unittest
sys.path.insert(0,'.')
s=unittest.defaultTestLoader.loadTestsFromName('apps.agents.tests.test_'+sys.argv[1])
r=unittest.TextTestRunner(stream=io.StringIO()).run(s)
if r.testsRun!=int(sys.argv[2]) or r.skipped or r.expectedFailures or r.unexpectedSuccesses:sys.exit(2)
print(json.dumps([len(r.failures),len(r.errors)]))
"""


def require(ok):
    if not ok:
        raise ValueError("invalid experiment input or evidence")


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def encode(value):
    return json.dumps(value, sort_keys=True, allow_nan=False, separators=(",", ":")).encode()


def protocol():
    return {f: sha((HERE / f).read_bytes()) for f in ("runner.py", "probe.py", "contracts.txt", "README.md")}


def git(*args):
    return ["git", "--no-replace-objects", "-C", str(REPO), *args]


def extract(root):
    require(subprocess.check_output(git("rev-parse", BASE + ":apps/agents"), text=True).strip() == TREE)
    with tempfile.TemporaryFile() as temp:
        subprocess.run(git("archive", BASE, "--", "apps/agents"), check=True, stdout=temp)
        temp.seek(0)
        with tarfile.open(fileobj=temp) as tar:
            require(all(m.isfile() or m.isdir() for m in tar))
            tar.extractall(root, filter="data")


def variants(code, edits):
    panel = {"original": code}
    for name, old, new in edits:
        require(code.count(old) == 1)
        panel[name] = code.replace(old, new, 1)
    require(len(set(panel.values())) == len(panel) == 5)
    return panel


def execute(root, args, values=None):
    start = time.monotonic_ns()
    try:
        result = subprocess.run(
            [sys.executable, "-IB", *args],
            cwd=root,
            input=encode(values),
            capture_output=True,
            env={"PATH": os.defpath, "TZ": "UTC", "PYTHONDONTWRITEBYTECODE": "1"},
            timeout=45,
            check=True,
        )
        return json.loads(result.stdout), None, time.monotonic_ns() - start
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, ValueError) as exc:
        return (
            None,
            "timeout" if isinstance(exc, subprocess.TimeoutExpired) else "probe_error",
            time.monotonic_ns() - start,
        )


def validate(name, cases):
    require(type(cases) is list and 8 <= len(cases) <= 16)
    seen = set()
    for x, y in cases:
        require(encode(x) not in seen)
        seen.add(encode(x))
        if name == "seed":
            require(type(x) in (str, int, float, bool, type(None)) and type(y) is bool)
            continue
        require(type(x) is list and all(type(v) is int for v in x))
        if name == "budget":
            require(
                len(x) == 4
                and all(1 <= n <= m for n, m in zip(x, [131072, 4096, 10**9, 10**9], strict=True))
                and type(y) is int
            )
        elif name == "schedule":
            size, start, step, h = x
            require(2 <= size <= 40 and 0 <= start <= 100 and 1 <= step <= 40 and 0 <= h <= size - 2)
            require(
                type(y) is list and all(type(z) is list and len(z) == 2 and all(type(v) is int for v in z) for z in y)
            )
        else:
            require(name == "holdout" and len(x) == 5 and all(abs(v) <= 10000 for v in x) and min(x[2:]) > 0)
            require(
                y
                in (
                    "return_advantage",
                    "drawdown_reduction_with_bounded_shortfall",
                    "excess_return_shortfall",
                    "neither_threshold_met",
                )
            )


def run(suite=None):
    require(sys.implementation.name == "cpython" and platform.python_version() == "3.12.16")
    if suite is not None:
        require(set(suite) == set(PANELS))
    rows = []
    times = {}
    for name, (module, count, edits) in PANELS.items():
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            extract(root)
            path = root / "apps" / "agents" / (module + ".py")
            if suite is not None:
                validate(name, suite[name])
                values = [x for x, y in suite[name]]
                answers = [y for x, y in suite[name]]
                if name == "holdout":
                    answers = [
                        [y in ("return_advantage", "drawdown_reduction_with_bounded_shortfall"), y] for y in answers
                    ]
            for label, code in variants(path.read_text(), edits).items():
                path.write_text(code)
                if suite is None:
                    outcome, error, ns = execute(root, ["-c", UNIT, module, str(count)])
                    failures = sum(outcome) if not error else None
                else:
                    outcome, error, ns = execute(root, [str(HERE / "probe.py"), name], values)
                    failures = (
                        sum(encode(a) != encode(b) for a, b in zip(outcome, answers, strict=True))
                        if not error
                        else None
                    )
                times[name + "/" + label] = ns
                rows.append(
                    dict(
                        panel=name,
                        variant=label,
                        sha256=sha(code.encode()),
                        failures=failures,
                        error=error,
                        tests=count if suite is None else len(values),
                    )
                )
    return rows, times


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("baseline")
    score = commands.add_parser("score")
    score.add_argument("suite", type=Path)
    score.add_argument("suite_sha")
    score.add_argument("baseline_sha")
    score.add_argument("head")
    score.add_argument("run_id", type=int)
    score.add_argument("attempt", type=int)
    args = parser.parse_args()
    if args.action == "score":
        require(not os.environ.get("GITHUB_ACTIONS") and args.run_id > 0 and args.attempt > 0)
        require(subprocess.check_output(git("rev-parse", "HEAD"), text=True).strip() == args.head)
    rows, times = run()
    stable = dict(protocol=protocol(), base=BASE, tree=TREE, python=platform.python_version(), rows=rows)
    digest = sha(encode(stable))
    report = dict(
        mode="procedural",
        independent=False,
        enforcement="observe_only",
        baseline=stable,
        baseline_ns=times,
        baseline_sha256=digest,
    )
    if args.action == "score":
        require(args.baseline_sha == digest and args.suite.stat().st_size <= 65536)
        raw = args.suite.read_bytes()
        require(sha(raw) == args.suite_sha)
        private, elapsed = run(json.loads(raw))
        require(
            all(
                (a["panel"], a["variant"], a["sha256"]) == (b["panel"], b["variant"], b["sha256"])
                for a, b in zip(rows, private, strict=True)
            )
        )
        report.update(
            private=private,
            private_ns=elapsed,
            suite_sha256=args.suite_sha,
            supplied_run=[args.run_id, args.attempt],
            supervisor_head=args.head,
            chronology_verified=False,
            model_cost_usd=None,
        )
    print(json.dumps(report, indent=2))
    if args.action == "baseline":
        print("RES04_PANEL_SHA256=" + digest)
    return int(
        any(r["error"] or (r["variant"] == "original" and r["failures"]) for r in rows + report.get("private", []))
    )


if __name__ == "__main__":
    raise SystemExit(main())
