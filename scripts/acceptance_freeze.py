"""Prepare and check advisory RES-04 freezes against independently supplied custody records."""

import argparse
import base64
import hashlib
import os
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

from check_pr_evidence import DIGEST, SHA, canonical, expect, object_keys, stamp, strict_load, text


def digest(path):
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as stream:
        expect(stat.S_ISREG(os.fstat(fd).st_mode), "expected regular file")
        first = stream.read(65536)
        expect(first, "empty input")
        result = hashlib.sha256(first)
        for chunk in iter(lambda: stream.read(65536), b""):
            result.update(chunk)
    return result.hexdigest()


def freeze(task, inputs, bundle, model, session, frozen_at):
    object_keys(task, "repository issue revision base_sha inputs_sha256 issued_at", "task")
    expect(task["repository"] == "ILayZ/QBT", "wrong repository")
    for key in ("issue", "revision"):
        expect(type(task[key]) is int and task[key] > 0, f"invalid {key}")
    expect(isinstance(task["base_sha"], str) and SHA.fullmatch(task["base_sha"]), "invalid base")
    expect(task["inputs_sha256"] == digest(inputs), "specification or contract changed")
    expect(all(text(item) and item.strip() for item in (model, session)), "missing agent identity")
    expect(stamp(task["issued_at"]) <= stamp(frozen_at), "freeze predates task")
    return {
        "schema": "qbt.acceptance-freeze.v1",
        "task": dict(task),
        "model": model,
        "session": session,
        "frozen_at": frozen_at,
        "bundle_sha256": digest(bundle),
    }


def verify(task, inputs, bundle, manifest, receipt):
    """The supervisor must supply the current task and receipt outside candidate control."""
    object_keys(receipt, "manifest_sha256 recorded_at first_access_at", "receipt")
    pin = receipt["manifest_sha256"]
    expect(isinstance(pin, str) and DIGEST.fullmatch(pin), "invalid manifest pin")
    object_keys(manifest, "schema task model session frozen_at bundle_sha256", "manifest")
    expected = freeze(task, inputs, bundle, manifest["model"], manifest["session"], manifest["frozen_at"])
    expect(canonical(expected) == canonical(manifest), "stale task or modified bundle")
    expect(hashlib.sha256(canonical(expected).encode()).hexdigest() == pin, "manifest differs from receipt")
    expect(
        stamp(expected["frozen_at"]) <= stamp(receipt["recorded_at"]) < stamp(receipt["first_access_at"]),
        "freeze must be recorded before implementation access",
    )


def verify_signed(task, inputs, bundle, manifest, custody_path, access_path, keys):
    """Keys and current task must come from the supervisor outside candidate control."""
    object_keys(keys, "custody access", "trusted keys")
    custody = strict_load(custody_path)
    access = strict_load(access_path)
    object_keys(custody, "source session manifest_sha256 recorded_at", "custody")
    object_keys(access, "source session manifest_sha256 first_access_at", "access")
    expect(custody["source"] != access["source"], "same source")
    expect(keys["custody"] != keys["access"], "same signer")
    receipt = dict(
        manifest_sha256=custody["manifest_sha256"],
        recorded_at=custody["recorded_at"],
        first_access_at=access["first_access_at"],
    )
    verify(task, inputs, bundle, manifest, receipt)
    with tempfile.TemporaryDirectory() as directory:
        allowed = Path(directory) / "allowed"
        for role, record, path in (("custody", custody, custody_path), ("access", access, access_path)):
            expect(text(record["source"]) and record["source"].strip(), "missing source")
            expect(record["session"] == manifest["session"], "wrong session")
            expect(record["manifest_sha256"] == receipt["manifest_sha256"], "different manifest")
            key = keys[role]
            expect(text(key), "missing key")
            blob = base64.b64decode(key, validate=True)
            expect(
                len(blob) == 51
                and blob.startswith(bytes.fromhex("0000000b") + b"ssh-ed25519" + bytes.fromhex("00000020"))
                and base64.b64encode(blob).decode() == key,
                "invalid Ed25519 key",
            )
            allowed.write_text(f"{role} ssh-ed25519 {key}\n")
            result = subprocess.run(
                [
                    "/usr/bin/ssh-keygen",
                    "-Y",
                    "verify",
                    "-f",
                    str(allowed),
                    "-I",
                    role,
                    "-n",
                    "qbt-" + role + "-v1",
                    "-s",
                    str(path) + ".sig",
                ],
                input=canonical(record).encode(),
                capture_output=True,
                env={"LC_ALL": "C"},
                timeout=10,
            )
            expect(result.returncode == 0, f"invalid {role} signature")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("task", type=Path)
    parser.add_argument("inputs", type=Path)
    parser.add_argument("bundle", type=Path)
    commands = parser.add_subparsers(required=True, dest="command")
    create = commands.add_parser("freeze")
    for name in ("model", "session", "frozen-at"):
        create.add_argument("--" + name, required=True)
    check = commands.add_parser("verify")
    check.add_argument("manifest", type=Path)
    check.add_argument("receipt", type=Path)
    signed = commands.add_parser("verify-signed")
    for name in ("manifest", "custody", "access", "keys"):
        signed.add_argument(name, type=Path)
    args = parser.parse_args()
    try:
        task = strict_load(args.task)
        if args.command == "freeze":
            result = freeze(task, args.inputs, args.bundle, args.model, args.session, args.frozen_at)
            sys.stdout.buffer.write(canonical(result).encode())
        elif args.command == "verify-signed":
            verify_signed(
                task,
                args.inputs,
                args.bundle,
                strict_load(args.manifest),
                args.custody,
                args.access,
                strict_load(args.keys),
            )
            print("Both signatures and chronology verified. Advisory only.")
        else:
            verify(task, args.inputs, args.bundle, strict_load(args.manifest), strict_load(args.receipt))
            print("Unsigned consistency only. Advisory only.")
    except (OSError, ValueError, RecursionError, subprocess.TimeoutExpired) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
