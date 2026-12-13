"""Public RES-04 rehearsal. Only the container imports candidate code."""

import argparse
import hashlib
import json
import os
import select
import subprocess
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

from acceptance_freeze import digest, freeze, verify
from check_pr_evidence import DIGEST, SHA, canonical, expect, object_keys, strict_load

REHEARSAL_ISSUED_AT = "2026-12-13T00:00:00Z"  # Synthetic, not a registry timestamp.
FIXTURE = Path(__file__).resolve().parents[1] / "verification/acceptance"
IMAGE = "python:3.15-slim-bookworm@sha256:498829c717b1e59fc42f0e7865eafe4e04ca0f70a3769d4ae70ba218df54507c"
PROBE = """
import json, sys
sys.path.insert(0, "/case")
import paper
for value in json.load(sys.stdin):
    try:
        result = paper.parse_decimal(value, "quantity", positive=True)
    except paper.InvalidInput:
        print("invalid")
    else:
        print(format(result, "f"))
"""


def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def pin(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def register(base, run, attempt):
    contract = FIXTURE / "contract.txt"
    task = dict(
        repository="ILayZ/QBT",
        issue=376,
        revision=1,
        issued_at=REHEARSAL_ISSUED_AT,
        base_sha=base,
        inputs_sha256=digest(contract),
    )
    manifest = freeze(task, contract, FIXTURE / "cases.json", "public-control", f"{run}/{attempt}", now())
    return {"manifest": manifest, "recorded_at": now(), "manifest_sha256": pin(manifest)}


def validate(record, expected_pin, base, run, attempt, access):
    expect(DIGEST.fullmatch(expected_pin) and pin(record) == expected_pin, "wrong registration")
    object_keys(record, "manifest recorded_at manifest_sha256", "registration")
    manifest = record["manifest"]
    current = register(base, run, attempt)["manifest"]
    expect(manifest["session"] == current["session"] and manifest["model"] == current["model"], "wrong run")
    receipt = dict(recorded_at=record["recorded_at"], manifest_sha256=record["manifest_sha256"], first_access_at=access)
    verify(current["task"], FIXTURE / "contract.txt", FIXTURE / "cases.json", manifest, receipt)
    return load_cases(FIXTURE / "cases.json")


def load_cases(path):
    cases = strict_load(path)
    expect(isinstance(cases, list) and 0 < len(cases) <= 64, "invalid case count")
    for case in cases:
        object_keys(case, "value expected", "case")
        expect(
            all(isinstance(v, str) and 0 < len(v) <= 64 and v.isascii() and v.isprintable() for v in case.values()),
            "invalid case",
        )
    return cases


class InvalidModule(ValueError):
    """The candidate did not provide a usable regular parser blob."""


def source(repo, sha):
    expect(SHA.fullmatch(sha), "invalid candidate SHA")
    git = ["git", "--no-replace-objects", "-C", str(repo)]
    actual = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()
    expect(actual == sha, "wrong checkout")
    entry = subprocess.check_output([*git, "ls-tree", "-l", sha, "--", "apps/agents/paper.py"], text=True).split()
    if (
        len(entry) != 5
        or entry[0] not in ("100644", "100755")
        or entry[1] != "blob"
        or not entry[3].isdigit()
        or not 0 < int(entry[3]) <= 512 * 1024
    ):
        raise InvalidModule("missing or invalid parser")
    return subprocess.check_output([*git, "cat-file", "blob", entry[2]])


def isolated(module, values):
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "paper.py"
        path.write_bytes(module)
        path.chmod(0o444)
        command = [
            "docker",
            "run",
            "--rm",
            "-i",
            "--network=none",
            "--read-only",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--user=65534:65534",
            "--pids-limit=16",
            "--memory=128m",
            "--cpus=1",
            "--log-driver=none",
            "--pull=never",
            "--mount",
            f"type=bind,src={path},dst=/case/paper.py,readonly",
            IMAGE,
            "timeout",
            "-k",
            "1",
            "8",
            "python",
            "-I",
            "-B",
            "-c",
            PROBE,
        ]
        with subprocess.Popen(
            command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
        ) as proc:
            try:
                proc.stdin.write(json.dumps(values).encode())
                proc.stdin.close()
                deadline = time.monotonic() + 12
                output = bytearray()
                while len(output) <= 4096:
                    remaining = deadline - time.monotonic()
                    expect(remaining > 0 and select.select([proc.stdout], [], [], remaining)[0], "probe timeout")
                    data = os.read(proc.stdout.fileno(), 4097 - len(output))
                    if not data:
                        break
                    output.extend(data)
                expect(len(output) <= 4096, "excess output")
                expect(proc.wait(timeout=12) == 0, "probe failed")
            finally:
                if proc.poll() is None:
                    proc.kill()
        lines = output.decode("ascii").splitlines()
        expect(len(lines) == len(values), "missing or extra results")
        return lines


def replay(module, cases):
    expect(cases, "no acceptance tests")
    guard = b"if positive and number == ZERO:"
    expect(module.count(guard) == 1, "seed no longer applicable")
    mutant = module.replace(guard, b"if positive and number < ZERO:")
    values = ["1.25", *[case["value"] for case in cases]]
    expected = [case["expected"] for case in cases]
    failures = {}
    for name, code in (("candidate", module), ("seeded", mutant)):
        baseline, *actual = isolated(code, values)
        expect(baseline == "1.25", "baseline failed")
        failures[name] = [i for i, (a, b) in enumerate(zip(actual, expected, strict=True)) if a != b]
    return failures


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["register", "replay"])
    parser.add_argument("base")
    parser.add_argument("run", type=int)
    parser.add_argument("attempt", type=int)
    parser.add_argument("--pin")
    parser.add_argument("--candidate")
    parser.add_argument("--repo", type=Path)
    args = parser.parse_args()
    path = Path("registration.json")
    if args.action == "register":
        record = register(args.base, args.run, args.attempt)
        with path.open("x") as stream:
            stream.write(canonical(record))
        print("pin=" + pin(record))
        return
    for name in ("GITHUB_EVENT_NAME", "GITHUB_REF", "TOOL_SHA", "REGISTRATION_ID", "GITHUB_SHA"):
        expect(os.environ.get(name), f"missing {name}")
    event = os.environ["GITHUB_EVENT_NAME"]
    ref = os.environ["GITHUB_REF"]
    tool = os.environ["TOOL_SHA"]
    artifact_id = int(os.environ["REGISTRATION_ID"])
    expect(SHA.fullmatch(tool) and tool == os.environ["GITHUB_SHA"], "unexpected tool revision")
    expect(artifact_id > 0, "invalid registration artifact")
    if event == "workflow_dispatch":
        expect(ref == "refs/heads/develop" and args.base == tool, "unexpected dispatch context")
    else:
        expect(
            event == "pull_request"
            and args.candidate == tool
            and ref.startswith("refs/pull/")
            and ref.endswith("/merge"),
            "unexpected PR context",
        )
    access = now()
    cases = validate(strict_load(path), args.pin, args.base, args.run, args.attempt, access)
    module = source(args.repo, args.candidate)
    subprocess.run(["docker", "pull", IMAGE], check=True, timeout=120)
    failures = replay(module, cases)
    expected = {"candidate": [], "seeded": [1]}
    report = dict(
        schema="qbt.public-replay.v2",
        event=event,
        ref=ref,
        tool_sha=tool,
        registration_artifact_id=artifact_id,
        custody="unsigned-runner-clock",
        expected_failures=expected,
        verdict="passed" if failures == expected else "failed",
        independent=False,
        registration=args.pin,
        run=args.run,
        attempt=args.attempt,
        candidate_base=args.base if event == "pull_request" else None,
        tested_sha=args.candidate,
        replay_started_at=access,
        image=IMAGE,
        cases=len(cases),
        failed_indices=failures,
    )
    Path("replay.json").write_text(canonical(report))
    expect(failures == expected, "unexpected acceptance outcome")


if __name__ == "__main__":
    main()
