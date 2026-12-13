"""Prepare and check advisory RES-04 freezes against independently supplied custody records."""

import argparse
import hashlib
import sys
from pathlib import Path

from check_pr_evidence import DIGEST, SHA, canonical, expect, object_keys, stamp, strict_load, text


def digest(path):
    with path.open("rb") as stream:
        first = stream.read(65536)
        expect(first, "empty input")
        result = hashlib.sha256(first)
        for chunk in iter(lambda: stream.read(65536), b""):
            result.update(chunk)
    return result.hexdigest()


def freeze(task, inputs, bundle, model, session, frozen_at):
    object_keys(task, "repository issue revision base_sha inputs_sha256", "task")
    expect(task["repository"] == "ILayZ/QBT", "wrong repository")
    for key in ("issue", "revision"):
        expect(type(task[key]) is int and task[key] > 0, f"invalid {key}")
    expect(isinstance(task["base_sha"], str) and SHA.fullmatch(task["base_sha"]), "invalid base")
    expect(task["inputs_sha256"] == digest(inputs), "specification or contract changed")
    expect(all(text(item) and item.strip() for item in (model, session)), "missing agent identity")
    stamp(frozen_at)
    return {
        "schema": "qbt.acceptance-freeze.v1",
        "task": task,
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
    args = parser.parse_args()
    try:
        task = strict_load(args.task)
        if args.command == "freeze":
            result = freeze(task, args.inputs, args.bundle, args.model, args.session, args.frozen_at)
            sys.stdout.buffer.write(canonical(result).encode())
        else:
            verify(task, args.inputs, args.bundle, strict_load(args.manifest), strict_load(args.receipt))
            print("Freeze matches supplied records. Advisory only.")
    except (OSError, ValueError, RecursionError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
