"""RES-04 experiment 1. Public baseline and private scoring for one reviewed snapshot only."""

import argparse
import hashlib
import json
import os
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


def baseline():
    rows = []
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        panel = snapshot(root)
        public = load_cases(PUBLIC)
        for name, module in panel.items():
            (root / PARSER).write_bytes(module)
            run = subprocess.run(
                [sys.executable, "-IB", "-c", UNIT], cwd=root, env=ENV, capture_output=True, timeout=60, check=True
            )
            result = json.loads(run.stdout)
            rows.append(
                dict(
                    name=name,
                    module_sha256=sha(module),
                    unit=result,
                    public_mismatches=score((root / PARSER).parent, public),
                )
            )
    expect(
        not any(rows[0]["unit"][k] for k in ("errors", "failures")) and rows[0]["public_mismatches"] == 0,
        "original failed",
    )
    expect(rows[-1]["public_mismatches"] > 0, "positive control missed")
    return dict(
        schema="qbt.procedural-baseline.v1",
        mode="procedural",
        independent=False,
        enforcement="observe_only",
        base_sha=BASE,
        runner_sha256=sha(Path(__file__).read_bytes()),
        probe_sha256=sha(PROBE.encode()),
        public_sha256=sha(PUBLIC.read_bytes()),
        rows=rows,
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


def private_report(folder, baseline_pin):
    expect(not os.environ.get("GITHUB_ACTIONS"), "private scoring is offline only")
    public = baseline()
    expect(pin(public) == baseline_pin, "hosted baseline mismatch")
    cases, manifest = private_cases(folder)
    public_values = {x["value"] for x in load_cases(PUBLIC)} | {"1.25"}
    extra = [x for x in cases if x["value"] not in public_values]
    expect(extra, "no additional inputs")
    rows = []
    start = time.monotonic_ns()
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        for (name, module), row in zip(snapshot(root).items(), public["rows"], strict=True):
            expect(row["module_sha256"] == sha(module) and name == row["name"], "panel mismatch")
            (root / PARSER).write_bytes(module)
            rows.append(
                dict(
                    **row,
                    private_mismatches=score((root / PARSER).parent, cases),
                    additional_mismatches=score((root / PARSER).parent, extra),
                )
            )
    return dict(
        schema="qbt.procedural-score.v1",
        mode="procedural",
        independent=False,
        signatures_verified=False,
        enforcement="observe_only",
        base_sha=BASE,
        manifest_sha256=pin(manifest),
        baseline_sha256=baseline_pin,
        frozen_at=manifest["frozen_at"],
        case_count=len(cases),
        additional_inputs=len(extra),
        rows=rows,
        private_panel_ns=time.monotonic_ns() - start,
        design_cost_usd=None,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="mode", required=True)
    sub.add_parser("baseline")
    private = sub.add_parser("score")
    private.add_argument("folder", type=Path)
    private.add_argument("baseline_pin")
    args = parser.parse_args()
    if args.mode == "baseline":
        report = baseline()
        print(canonical(report))
        print("RES04_BASELINE_SHA256=" + pin(report))
        return 0
    report = private_report(args.folder, args.baseline_pin)
    print(canonical(report))
    return int(report["rows"][0]["private_mismatches"] > 0)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, TypeError, KeyError, StopIteration, subprocess.SubprocessError, tarfile.TarError):
        print("RES-04 procedural experiment unavailable", file=sys.stderr)
        raise SystemExit(2) from None
