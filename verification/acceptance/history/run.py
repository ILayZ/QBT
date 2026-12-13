"""Replay only the five reviewed commit pairs below. Run from the repository root."""

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PROBE = ROOT / "probe.py"
CASES = [
    (
        "timestamps",
        "gate",
        223,
        "2c78ca1580c512914df42258518785e9c84ec5fa",
        "5b48993b5f009ffc12dc28e65c3e3e8f366ebba2",
        5,
        "accepted",
        "rejected",
    ),
    (
        "calendar",
        "gate",
        223,
        "5b48993b5f009ffc12dc28e65c3e3e8f366ebba2",
        "1827c4c3f20d29011d662c56dfbe17e885ec6bbb",
        6,
        [0, 3, 7, 10, 16, 19, 22],
        [0, 3, 9, 12, 18, 21],
    ),
    (
        "budget",
        "collector",
        228,
        "6334832294af07d5d7fa8d3989f2e7436f242614",
        "8aeead382c65dda58f6aafefb48ecf147d85b382",
        9,
        "accepted",
        "rejected",
    ),
    (
        "twr",
        "bootstrap",
        241,
        "349aa8faaa9d425f30252deb8ba4d9e4278e94c2",
        "d41ea5581ba3ee846ec5858d7e7aa637f30024e0",
        4,
        "unavailable",
        "rejected",
    ),
    (
        "race",
        "feed",
        253,
        "5524dd73d84cec9336d92f09ef5202198346d733",
        "2a1db1e78cd9ee1c17f10448c9f7610998222b5c",
        16,
        ["slot_expired", 1],
        ["already_captured", 1],
    ),
]


def snapshot(directory, revision, parent):
    # Use the original tests for both sides, including all imported fixture helpers.
    for sha, paths in [(revision, ["apps/agents", ":(exclude)apps/agents/tests"]), (parent, ["apps/agents/tests"])]:
        with tempfile.TemporaryFile() as archive:
            subprocess.run(["git", "--no-replace-objects", "archive", sha, "--", *paths], stdout=archive, check=True)
            archive.seek(0)
            with tarfile.open(fileobj=archive) as tar:
                if any(not (m.isfile() or m.isdir()) for m in tar):
                    raise ValueError("unexpected archive member")
                tar.extractall(directory, filter="data")


def execute(revision, parent, module, mode, expected, image):
    with tempfile.TemporaryDirectory() as directory:
        snapshot(directory, revision, parent)
        command = [sys.executable, "-IB", str(PROBE), module, mode]
        if image:
            # Only the extracted module tree and probe enter each disposable container.
            Path(directory).chmod(0o755)
            command = [
                "docker",
                "run",
                "--rm",
                "--network=none",
                "--read-only",
                "--cap-drop=ALL",
                "--security-opt=no-new-privileges",
                "--user=65534:65534",
                "--pids-limit=64",
                "--memory=512m",
                "--cpus=1",
                "--pull=never",
                "--tmpfs",
                "/tmp:rw,noexec,nosuid,size=128m",
                "--mount",
                f"type=bind,src={directory},dst=/snapshot,readonly",
                "--mount",
                f"type=bind,src={PROBE},dst=/probe.py,readonly",
                "--workdir",
                "/snapshot",
                "--env",
                "PYTHONDONTWRITEBYTECODE=1",
                image,
                "timeout",
                "-k",
                "2",
                "50",
                "python",
                "-IB",
                "/probe.py",
                module,
                mode,
            ]
        result = subprocess.run(
            command,
            cwd=directory,
            env={"PATH": os.defpath, "PYTHONDONTWRITEBYTECODE": "1", "TZ": "UTC"},
            capture_output=True,
            timeout=60,
        )
        if result.returncode:
            raise RuntimeError(f"{revision} {mode}: {result.stderr.decode(errors='replace')[-1500:]}")
        row = json.loads(result.stdout)
        if (
            json.dumps(row["value"]) != json.dumps(expected)
            or type(row["elapsed_ns"]) is not int
            or row["elapsed_ns"] < 0
        ):
            raise ValueError(f"unexpected {mode} outcome at {revision}: {row!r}")
        return row


def run(image):
    start = time.perf_counter_ns()
    rows = []
    for name, module, pr, parent, fix, count, before, after in CASES:
        actual = subprocess.check_output(["git", "--no-replace-objects", "rev-parse", fix + "^"], text=True).strip()
        if actual != parent or before == after:
            raise ValueError("invalid historical pair")
        rows.append(
            dict(
                case=name,
                pr=pr,
                module="test_lab_" + module,
                parent=parent,
                fix=fix,
                baseline=execute(parent, parent, module, "baseline", count, image),
                before=execute(parent, parent, module, name, before, image),
                after=execute(fix, parent, module, name, after, image),
            )
        )
    if len({r["case"] for r in rows}) != 5:
        raise ValueError("incomplete pilot")
    return dict(
        schema="qbt.historical-replay.v1",
        independent=False,
        method="retrospective_known_fix",
        image=image,
        host_python=sys.version.split()[0],
        probe_sha256=hashlib.sha256(PROBE.read_bytes()).hexdigest(),
        runner_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        cases=rows,
        wall_ns=time.perf_counter_ns() - start,
        model_calls_during_replay=0,
        design_cost_usd=None,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--docker", action="store_true", help="Use the deployed agent image in isolated containers")
    args = parser.parse_args()
    image = None
    if args.docker:
        image = Path("apps/agents/deploy/Dockerfile").read_text().splitlines()[0].split()[1]
        if not image.startswith("python:") or "@sha256:" not in image:
            raise ValueError("deployment image must be pinned")
        subprocess.run(["docker", "pull", image], check=True, timeout=120)
    report = run(image)
    with args.output.open("x") as stream:
        json.dump(report, stream, indent=2)
        stream.write("\n")
