"""Run signed, data-only decimal acceptance cases against one supervisor-selected merge."""

import argparse
import base64
import hashlib
import os
import stat
import subprocess
import tempfile
import time
from pathlib import Path

from acceptance_freeze import verify_signed
from acceptance_replay import IMAGE, InvalidModule, isolated, load_cases, now, pin, source
from check_pr_evidence import canonical, expect, identity, object_keys, stamp, strict_load


def stage(path, target):
    # Keep the exact bytes checked by verify_signed private until execution finishes.
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        expect(stat.S_ISREG(os.fstat(fd).st_mode), "expected regular input")
        data = stream.read(65537)
    expect(0 < len(data) <= 65536, "invalid input size")
    target.write_bytes(data)


def merge_tree(repo, base, head, tested):
    def git(*args):
        return subprocess.check_output(
            ["git", "--no-replace-objects", "-C", str(repo), *args], text=True, stderr=subprocess.DEVNULL, timeout=30
        ).strip()

    expect(git("show", "-s", "--format=%P", tested).split() == [base, head] and base != head, "merge parents mismatch")
    tree = git("rev-parse", tested + "^{tree}")
    expect(git("merge-tree", "--write-tree", base, head) == tree, "merge tree mismatch")
    return tree


def fingerprint(key):
    digest = hashlib.sha256(base64.b64decode(key, validate=True)).digest()
    return "SHA256:" + base64.b64encode(digest).decode().rstrip("=")


def require_image():
    subprocess.run(
        ["docker", "image", "inspect", IMAGE],
        check=True,
        timeout=15,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def compare(module, values, cases):
    require_image()
    try:
        actual = isolated(module, ["1.25", *values])
        if len(actual) != len(values) + 1:
            return None, "malformed_output"
        if actual[0] != "1.25":
            return None, "positive_control"
        actual = actual[1:]
        failures = sum(value != case["expected"] for value, case in zip(actual, cases, strict=True))
        return failures, "mismatch" if failures else None
    except subprocess.TimeoutExpired:
        return None, "timeout"
    except BrokenPipeError:
        return None, "crash"
    except ValueError as error:
        return None, {"probe timeout": "timeout", "probe failed": "crash"}.get(str(error), "malformed_output")


def evaluate(supervisor, package, repo):
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        for name in ("task.json", "selection.json", "keys.json", "candidate.json"):
            stage(supervisor / name, root / name)
        task = strict_load(root / "task.json")
        selected = strict_load(root / "selection.json")
        object_keys(selected, "manifest_sha256", "selection")
        keys = strict_load(root / "keys.json")
        context = strict_load(root / "candidate.json")
        object_keys(context, "repository pull_request base_sha head_sha tested_sha", "candidate")
        base, head, tested = (context[k] for k in ("base_sha", "head_sha", "tested_sha"))
        identity(context["repository"], context["pull_request"], base, head, tested)
        expect(context["repository"] == task["repository"] and base == task["base_sha"], "task mismatch")
        for name in ("manifest.json", "inputs", "cases.json", "custody", "custody.sig", "access", "access.sig"):
            stage(package / name, root / name)
        manifest = strict_load(root / "manifest.json")
        expect(pin(manifest) == selected["manifest_sha256"], "unselected manifest")
        verify_signed(task, root / "inputs", root / "cases.json", manifest, root / "custody", root / "access", keys)
        expect(stamp(strict_load(root / "access")["first_access_at"]) <= stamp(now()), "future access")
        cases = load_cases(root / "cases.json")
        values = [case["value"] for case in cases]
        expect(len(set(values)) == len(values), "duplicate test input")
        tree = merge_tree(repo, base, head, tested)
        start = time.monotonic_ns()
        try:
            module = source(repo, tested)
        except InvalidModule:
            module = None
            failures, reason = None, "invalid_module"
        else:
            failures, reason = compare(module, values, cases)
        return dict(
            schema="qbt.signed-decimal-pilot.v2",
            **context,
            issue=task["issue"],
            revision=task["revision"],
            manifest_sha256=pin(manifest),
            tested_tree=tree,
            reason=reason,
            key_fingerprints={role: fingerprint(key) for role, key in keys.items()},
            keys_sha256=pin(keys),
            module_sha256=hashlib.sha256(module).hexdigest() if module is not None else None,
            image=IMAGE,
            signatures_verified=True,
            independent=False,
            enforcement="observe_only",
            cases=len(cases),
            failures=failures,
            verdict="failed" if reason else "passed",
            execution_ns=time.monotonic_ns() - start,
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("supervisor", "package", "repo"):
        parser.add_argument(name, type=Path)
    args = parser.parse_args()
    try:
        report = evaluate(args.supervisor, args.package, args.repo)
    except (AttributeError, ValueError, TypeError, KeyError, OSError, RecursionError, subprocess.SubprocessError):
        # No raw case data, output or service identities in the supervisor log.
        parser.exit(2, "Signed pilot unavailable. Check custody, inputs, merge and runner.\n")
    print(canonical(report), end="")
    return int(report["verdict"] == "failed")


if __name__ == "__main__":
    raise SystemExit(main())
