"""Run signed, data-only decimal acceptance cases against one supervisor-selected merge."""

import argparse
import hashlib
import os
import stat
import subprocess
import tempfile
import time
from pathlib import Path

from acceptance_freeze import verify_signed
from acceptance_replay import IMAGE, isolated, load_cases, now, pin, source
from check_pr_evidence import canonical, expect, identity, object_keys, stamp, strict_load


def stage(path, target):
    # Keep the exact bytes checked by verify_signed private until execution finishes.
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        expect(stat.S_ISREG(os.fstat(fd).st_mode), "expected regular input")
        data = stream.read(65537)
    expect(0 < len(data) <= 65536, "invalid input size")
    target.write_bytes(data)


def evaluate(supervisor, package, repo):
    task = strict_load(supervisor / "task.json")
    selected = strict_load(supervisor / "selection.json")
    object_keys(selected, "manifest_sha256", "selection")
    keys = strict_load(supervisor / "keys.json")
    context = strict_load(supervisor / "candidate.json")
    object_keys(context, "repository pull_request base_sha head_sha tested_sha", "candidate")
    base, head, tested = (context[k] for k in ("base_sha", "head_sha", "tested_sha"))
    identity(context["repository"], context["pull_request"], base, head, tested)
    expect(context["repository"] == task["repository"] and base == task["base_sha"], "task mismatch")
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        for name in ("manifest.json", "inputs", "cases.json", "custody", "custody.sig", "access", "access.sig"):
            stage(package / name, root / name)
        manifest = strict_load(root / "manifest.json")
        expect(pin(manifest) == selected["manifest_sha256"], "unselected manifest")
        verify_signed(task, root / "inputs", root / "cases.json", manifest, root / "custody", root / "access", keys)
        expect(stamp(strict_load(root / "access")["first_access_at"]) <= stamp(now()), "future access")
        cases = load_cases(root / "cases.json")
        values = [case["value"] for case in cases]
        expect(len(set(values)) == len(values), "duplicate test input")
        parents = subprocess.check_output(
            ["git", "--no-replace-objects", "-C", str(repo), "show", "-s", "--format=%P", tested], text=True, timeout=10
        ).split()
        expect(parents == [base, head] and base != head, "merge parents mismatch")
        module = source(repo, tested)
        start = time.monotonic_ns()
        actual = isolated(module, values)
        failures = sum(value != case["expected"] for value, case in zip(actual, cases, strict=True))
        return dict(
            schema="qbt.signed-decimal-pilot.v1",
            **context,
            issue=task["issue"],
            revision=task["revision"],
            manifest_sha256=pin(manifest),
            keys_sha256=pin(keys),
            module_sha256=hashlib.sha256(module).hexdigest(),
            image=IMAGE,
            signatures_verified=True,
            independent=False,
            enforcement="observe_only",
            cases=len(cases),
            failures=failures,
            verdict="failed" if failures else "passed",
            execution_ns=time.monotonic_ns() - start,
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("supervisor", "package", "repo"):
        parser.add_argument(name, type=Path)
    args = parser.parse_args()
    try:
        report = evaluate(args.supervisor, args.package, args.repo)
    except (ValueError, TypeError, KeyError, OSError, RecursionError, subprocess.SubprocessError):
        # No raw case data, output or service identities in the supervisor log.
        parser.exit(2, "Signed pilot unavailable. Check custody, inputs, merge and runner.\n")
    print(canonical(report), end="")
    return int(report["failures"] > 0)


if __name__ == "__main__":
    raise SystemExit(main())
