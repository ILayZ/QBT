"""RES-04 experiment 1. Public baseline and private scoring for one reviewed snapshot only."""

import argparse
import hashlib
import json
import os
import platform
import re
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path

from acceptance_freeze import freeze
from acceptance_pilot import stage
from acceptance_replay import PROBE, load_cases, pin
from check_pr_evidence import canonical, expect, object_keys, strict_load

BASE = "da2db11ee0efff1e73a1222df2a6690b831d92d5"
MODULE = "43febdac2be6fff4161b8850860c7086a31a57f8e2316633166a22c85282db6c"
ROOT = Path(__file__).resolve().parents[1]
PARSER = "apps/agents/paper.py"
PUBLIC = ROOT / "verification/acceptance/cases.json"
ENV = {"PATH": os.defpath, "PYTHONDONTWRITEBYTECODE": "1", "TZ": "UTC"}
UNIT = """
import io,json,sys,unittest
sys.path.insert(0, ".")
suite=unittest.defaultTestLoader.loadTestsFromName("apps.agents.tests.test_paper")
r=unittest.TextTestRunner(stream=io.StringIO()).run(suite)
if r.testsRun != 8 or r.skipped or r.expectedFailures or r.unexpectedSuccesses:
    raise SystemExit(2)
print(json.dumps({"tests":r.testsRun,"errors":len(r.errors),"failures":len(r.failures)}))
"""


def sha(data):
    return hashlib.sha256(data).hexdigest()


def variants(module):
    expect(sha(module) == MODULE, "unreviewed module")
    panel = {"original": module}
    line = next(row for row in module.splitlines() if row.startswith(b"FIXED_DECIMAL = "))
    # Exhaust both endpoints of every finite repetition, one legal +/-1 edit at a time.
    for index, match in enumerate(re.finditer(rb"\{([0-9]+),([0-9]+)\}", line)):
        for side in (0, 1):
            for delta in (-1, 1):
                bounds = list(map(int, match.groups()))
                bounds[side] += delta
                if not 0 <= bounds[0] <= bounds[1]:
                    continue
                replacement = ("{%d,%d}" % tuple(bounds)).encode()
                edited = line[: match.start()] + replacement + line[match.end() :]
                panel[f"range-{index}-{side}-{delta:+d}"] = module.replace(line, edited, 1)
    guard = b"if positive and number == ZERO:"
    panel["zero-control"] = module.replace(guard, b"if positive and number < ZERO:", 1)
    expect(len(set(panel.values())) == len(panel) == 9, "incomplete panel")
    return panel


def snapshot(root):
    with tempfile.TemporaryFile() as output:
        subprocess.run(
            ["git", "--no-replace-objects", "-C", str(ROOT), "archive", BASE, "--", "apps/agents"],
            stdout=output,
            check=True,
        )
        output.seek(0)
        with tarfile.open(fileobj=output) as archive:
            expect(all(m.isdir() or m.isfile() for m in archive), "unexpected archive member")
            archive.extractall(root, filter="data")
    return variants((root / PARSER).read_bytes())


def score(directory, cases):
    # Only the hash-locked parser and deterministic edits above are eligible for local execution.
    values = [case["value"] for case in cases]
    result = subprocess.run(
        [sys.executable, "-IB", "-c", PROBE.replace('"/case"', '"."')],
        cwd=directory,
        env=ENV,
        input=json.dumps(values).encode(),
        capture_output=True,
        timeout=10,
        check=True,
    )
    lines = result.stdout.decode("ascii").splitlines()
    expect(len(lines) == len(values), "incomplete probe")
    return sum(value != case["expected"] for value, case in zip(lines, cases, strict=True))


def runtime():
    expect(sys.implementation.name == "cpython" and sys.version_info[:2] == (3, 12), "requires CPython 3.12")
    return {"implementation": sys.implementation.name, "version": platform.python_version()}


def measure(call, name, phase, times, errors):
    start = time.monotonic_ns()
    try:
        return call()
    except (subprocess.TimeoutExpired, subprocess.CalledProcessError, ValueError) as exc:
        reason = "timeout" if isinstance(exc, subprocess.TimeoutExpired) else "probe_error"
        print(f"{name} {phase} {reason}", file=sys.stderr)
        if name == "original":
            raise ValueError("invalid original") from exc
        errors[phase] = reason
        return None
    finally:
        times[phase] = time.monotonic_ns() - start


def units(root):
    run = subprocess.run(
        [sys.executable, "-IB", "-c", UNIT], cwd=root, env=ENV, capture_output=True, timeout=60, check=True
    )
    return json.loads(run.stdout)


def baseline_pin(report):
    # Only durations and compiler/build text may vary between matching runtimes.
    return pin({k: v for k, v in report.items() if k not in ("timings_ns", "sys_version")})


def baseline():
    interpreter = runtime()
    rows = []
    times = {}
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        start = time.monotonic_ns()
        panel = snapshot(root)
        times["snapshot"] = time.monotonic_ns() - start
        public = load_cases(PUBLIC)
        for name, module in panel.items():
            (root / PARSER).write_bytes(module)
            errors = {}
            times[name] = {}
            result = measure(lambda: units(root), name, "unit", times[name], errors)
            count = measure(lambda: score((root / PARSER).parent, public), name, "public", times[name], errors)
            rows.append(dict(name=name, module_sha256=sha(module), unit=result, public_mismatches=count, errors=errors))
    expect(
        not any(rows[0]["unit"][k] for k in ("errors", "failures")) and rows[0]["public_mismatches"] == 0,
        "original failed",
    )
    control = rows[-1]["public_mismatches"]
    expect(control is None or control > 0, "positive control missed")
    return dict(
        schema="qbt.procedural-baseline.v2",
        mode="procedural",
        independent=False,
        enforcement="observe_only",
        base_sha=BASE,
        runner_sha256=sha(Path(__file__).read_bytes()),
        probe_sha256=sha(PROBE.encode()),
        public_sha256=sha(PUBLIC.read_bytes()),
        rows=rows,
        runtime=interpreter,
        sys_version=sys.version,
        timings_ns=times,
    )


def private_cases(folder):
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        for part, names in [
            ("supervisor", ["task.json", "selection.json"]),
            ("package", ["inputs", "cases.json", "manifest.json"]),
        ]:
            for name in names:
                stage(folder / part / name, root / name)
        task = strict_load(root / "task.json")
        selection = strict_load(root / "selection.json")
        object_keys(selection, "manifest_sha256", "selection")
        manifest = strict_load(root / "manifest.json")
        expect(task["base_sha"] == BASE and task["issue"] == 376 and task["revision"] == 2026121301, "wrong task")
        expected = freeze(
            task, root / "inputs", root / "cases.json", manifest["model"], manifest["session"], manifest["frozen_at"]
        )
        expect(
            canonical(expected) == canonical(manifest) and pin(expected) == selection["manifest_sha256"], "wrong pin"
        )
        cases = load_cases(root / "cases.json")
        expect(len({x["value"] for x in cases}) == len(cases), "duplicate input")
        expect(
            any(x["expected"] != "invalid" for x in cases) and any(x["expected"] == "invalid" for x in cases),
            "insufficient controls",
        )
        return cases, manifest


def private_report(folder, expected_pin, run_id, attempt, pr_head):
    expect(not os.environ.get("GITHUB_ACTIONS"), "private scoring is offline only")
    expect(type(run_id) is int and run_id > 0 and type(attempt) is int and attempt > 0, "invalid hosted run")
    checkout = subprocess.check_output(["git", "-C", str(ROOT), "rev-parse", "HEAD"], text=True).strip()
    expect(checkout == pr_head, "wrong supervisor checkout")
    public = baseline()
    expect(baseline_pin(public) == expected_pin, "hosted baseline mismatch")
    cases, manifest = private_cases(folder)
    public_values = {x["value"] for x in load_cases(PUBLIC)} | {"1.25"}
    extra = [x for x in cases if x["value"] not in public_values]
    expect(extra, "no additional inputs")
    rows = []
    times = public["timings_ns"]
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        start = time.monotonic_ns()
        panel = snapshot(root)
        times["private_snapshot"] = time.monotonic_ns() - start
        for (name, module), row in zip(panel.items(), public["rows"], strict=True):
            expect(row["module_sha256"] == sha(module) and name == row["name"], "panel mismatch")
            (root / PARSER).write_bytes(module)
            errors = dict(row["errors"])
            full = measure(lambda: score((root / PARSER).parent, cases), name, "private", times[name], errors)
            additional = measure(lambda: score((root / PARSER).parent, extra), name, "additional", times[name], errors)
            rows.append(row | dict(private_mismatches=full, additional_mismatches=additional, errors=errors))
    return dict(
        schema="qbt.procedural-score.v2",
        mode="procedural",
        independent=False,
        signatures_verified=False,
        enforcement="observe_only",
        base_sha=BASE,
        manifest_sha256=pin(manifest),
        operator_supplied_baseline_sha256=expected_pin,
        operator_supplied_run=dict(id=run_id, attempt=attempt, pr_head=pr_head),
        supervisor_checkout=checkout,
        runtime=public["runtime"],
        sys_version=sys.version,
        chronology_verified=False,
        designer_isolation_verified=False,
        supervisor_saw_private_cases_before_protocol=True,
        claimed_frozen_at=manifest["frozen_at"],
        case_count=len(cases),
        additional_inputs=len(extra),
        rows=rows,
        timings_ns=times,
        design_cost_usd=None,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="mode", required=True)
    sub.add_parser("baseline")
    private = sub.add_parser("score")
    private.add_argument("folder", type=Path)
    private.add_argument("baseline_pin")
    private.add_argument("--run-id", required=True, type=int)
    private.add_argument("--attempt", required=True, type=int)
    private.add_argument("--pr-head", required=True)
    args = parser.parse_args()
    if args.mode == "baseline":
        report = baseline()
        print(canonical(report))
        print("RES04_BASELINE_SHA256=" + baseline_pin(report))
        return 0
    report = private_report(args.folder, args.baseline_pin, args.run_id, args.attempt, args.pr_head)
    print(canonical(report))
    return int(any(report["rows"][0][k] for k in ("private_mismatches", "additional_mismatches")))


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, TypeError, KeyError, StopIteration, subprocess.SubprocessError, tarfile.TarError):
        print("RES-04 procedural experiment unavailable", file=sys.stderr)
        raise SystemExit(2) from None
