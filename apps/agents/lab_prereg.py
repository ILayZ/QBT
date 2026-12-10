"""Verify independent, offline Agent Lab preregistration receipts."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

KINDS = ("scripted", "captured", "paper-venue")
SCREEN = ("plan", "prompt", "model", "dataset", "assumptions")
SEALED = ("final-plan", "final-dataset")
HEX = re.compile(r"[0-9a-f]{64}")
RUN = re.compile(r"[A-Za-z0-9_-]{1,64}")
UTC = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")
VERSION = "qbt-lab-prereg-v1"


def canonical(document: dict[str, Any]) -> bytes:
    return (json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=True) + "\n").encode()


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def file_digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def read_document(path: Path) -> tuple[dict[str, Any], bytes]:
    with path.open("rb") as stream:
        raw = stream.read(16385)
    if len(raw) > 16384:
        raise ValueError(f"{path.name}: document is too large")
    doc = json.loads(raw)
    if not isinstance(doc, dict) or canonical(doc) != raw:
        raise ValueError(f"{path.name}: expected a canonical JSON object")
    return doc, raw


def hex_digest(value: Any) -> bool:
    return isinstance(value, str) and HEX.fullmatch(value) is not None


def timestamp(value: Any) -> datetime:
    if not isinstance(value, str) or not UTC.fullmatch(value):
        raise ValueError("use UTC seconds, YYYY-MM-DDTHH:MM:SSZ")
    return datetime.fromisoformat(value)


def paths(args: argparse.Namespace, names: tuple[str, ...]) -> dict[str, str]:
    return {name: file_digest(getattr(args, name.replace("-", "_"))) for name in names}


def commitment(args: argparse.Namespace) -> dict[str, Any]:
    files = paths(args, SCREEN + SEALED)
    result = {"schema": VERSION, "run": args.run, "outcome": args.outcome, "files": files}
    validate_commitment(result)
    return result


def validate_commitment(doc: dict[str, Any]) -> None:
    if (
        set(doc) != {"schema", "run", "outcome", "files"}
        or doc["schema"] != VERSION
        or not isinstance(doc["run"], str)
        or not RUN.fullmatch(doc["run"])
        or doc["outcome"] not in KINDS
        or not isinstance(doc["files"], dict)
        or set(doc["files"]) != set(SCREEN + SEALED)
        or not all(hex_digest(val) for val in doc["files"].values())
    ):
        raise ValueError("invalid preregistration commitment")
    if doc["files"]["dataset"] == doc["files"]["final-dataset"]:
        raise ValueError("screen and final datasets must not be identical")
    if len({doc["files"][name] for name in SCREEN}) != len(SCREEN):
        raise ValueError("screen artifact roles must have distinct digests")


def receipt(args: argparse.Namespace) -> dict[str, Any]:
    timestamp(args.at)
    if not hex_digest(args.subject):
        raise ValueError("subject must be a SHA-256 digest")
    return {"schema": VERSION, "event": args.event, "subject": args.subject, "at": args.at}


def openssl(*command: str, data: bytes = b"") -> bytes:
    result = subprocess.run(
        ["openssl", *command], input=data, capture_output=True, timeout=5, check=False
    )
    if result.returncode:
        raise ValueError("OpenSSL rejected the key or signature")
    return result.stdout


def verify_receipt(directory: Path, event: str, subject: str, key: bytes) -> tuple[datetime, str]:
    doc, raw = read_document(directory / f"{event}.json")
    if (
        set(doc) != {"schema", "event", "subject", "at"}
        or doc["schema"] != VERSION
        or doc["event"] != event
        or doc["subject"] != subject
    ):
        raise ValueError(f"{event}: receipt does not bind the expected event and digest")
    at = timestamp(doc["at"])
    signature = (directory / f"{event}.sig").read_bytes()
    if len(signature) != 64:
        raise ValueError(f"{event}: expected a detached Ed25519 signature")
    with tempfile.TemporaryDirectory() as working:
        local = Path(working)
        (local / "key.der").write_bytes(key)
        (local / "receipt").write_bytes(raw)
        (local / "signature").write_bytes(signature)
        # For Ed25519, pkeyutl's one-shot mode requires a seekable input file.
        openssl(
            "pkeyutl", "-verify", "-pubin", "-rawin", "-keyform", "DER",
            "-inkey", str(local / "key.der"), "-in", str(local / "receipt"),
            "-sigfile", str(local / "signature"),
        )
    return at, digest(raw)


def format_utc(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


def verify(args: argparse.Namespace) -> dict[str, Any]:
    provided = {name for name in ("screen-report", "final-report", *SEALED)
                if getattr(args, name.replace("-", "_"), None) is not None}
    needed = {"screen": set(), "unlock": {"screen-report"}, "final": {"screen-report", "final-report", *SEALED}}
    if args.phase not in needed:
        raise ValueError("invalid verification phase")
    if provided != needed[args.phase]:
        names = ", ".join(sorted(needed[args.phase])) or "none"
        raise ValueError(f"{args.phase} requires exactly these phase-specific files: {names}")
    doc, raw = read_document(args.commitment)
    validate_commitment(doc)
    subject = digest(raw)
    keys = {}
    for role in ("anchor", "custodian"):
        key = openssl("pkey", "-pubin", "-outform", "DER", data=getattr(args, f"{role}_key").read_bytes())
        pin = getattr(args, f"{role}_pin")
        # Ed25519 SubjectPublicKeyInfo, RFC 8410: algorithm OID + 32-byte key.
        if not hex_digest(pin):
            raise ValueError(f"{role}: expected a bare lowercase 64-hex SHA-256 pin")
        if len(key) != 44 or not key.startswith(bytes.fromhex("302a300506032b6570032100")) or digest(key) != pin:
            raise ValueError(f"{role}: expected an Ed25519 public key matching the independently configured pin")
        keys[role] = key
    if keys["anchor"] == keys["custodian"]:
        raise ValueError("anchor and custodian must have distinct trusted keys")
    at, anchor_digest = verify_receipt(args.receipts, "anchor", subject, keys["anchor"])
    files = paths(args, SCREEN)
    if any(doc["files"][name] != value for name, value in files.items()):
        raise ValueError("screen input digest mismatch")
    summary = {
        "state": "anchor_verified", "run": doc["run"], "commitment_sha256": subject,
        "outcome": doc["outcome"], "anchor_at": format_utc(at), "anchor_receipt_sha256": anchor_digest,
    }
    if args.phase != "screen":
        screen = file_digest(args.screen_report)
        unlock_subject = digest(canonical({"commitment": subject, "screen_report": screen}))
        unlock, unlock_digest = verify_receipt(args.receipts, "unlock", unlock_subject, keys["custodian"])
        if at >= unlock:
            raise ValueError("anchor must precede human unlock")
        summary.update(
            state="unlock_verified", unlock_at=format_utc(unlock), unlock_receipt_sha256=unlock_digest,
            screen_report_sha256=screen,
        )
        if args.phase == "final":
            if any(doc["files"][name] != value for name, value in paths(args, SEALED).items()):
                raise ValueError("final input digest mismatch")
            final = file_digest(args.final_report)
            if final == screen:
                raise ValueError("screen and final reports must not be identical")
            report_subject = digest(canonical({"unlock_receipt": unlock_digest, "final_report": final}))
            reported, report_digest = verify_receipt(args.receipts, "report", report_subject, keys["custodian"])
            if unlock >= reported:
                raise ValueError("human unlock must precede final report receipt")
            summary.update(
                state="ready_for_human_review", report_at=format_utc(reported), final_report_sha256=final,
                report_receipt_sha256=report_digest,
            )
    return summary


def subject_for(args: argparse.Namespace) -> dict[str, str]:
    # The custodian uses this to prepare receipt drafts. It does not sign.
    doc, raw = read_document(args.commitment)
    validate_commitment(doc)
    key = digest(raw)
    if args.screen_report:
        key = digest(canonical({"commitment": key, "screen_report": file_digest(args.screen_report)}))
    if args.final_report:
        if not args.screen_report or not args.unlock_receipt:
            raise ValueError("final report binding requires the screen report and unlock receipt")
        unlock, data = read_document(args.unlock_receipt)
        if unlock.get("event") != "unlock" or unlock.get("subject") != key:
            raise ValueError("unlock receipt does not bind this commitment and screen report")
        key = digest(canonical({"unlock_receipt": digest(data), "final_report": file_digest(args.final_report)}))
    elif args.unlock_receipt:
        raise ValueError("unlock receipt requires a final report")
    return {"subject": key}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("commit")
    create.add_argument("--run", required=True)
    create.add_argument("--outcome", choices=KINDS, required=True)
    for name in SCREEN + SEALED:
        create.add_argument(f"--{name}", type=Path, required=True)
    draft = commands.add_parser("receipt")
    draft.add_argument("--event", choices=("anchor", "unlock", "report"), required=True)
    draft.add_argument("--subject", required=True)
    draft.add_argument("--at", required=True)
    subject = commands.add_parser("subject")
    subject.add_argument("--commitment", type=Path, required=True)
    subject.add_argument("--screen-report", type=Path)
    subject.add_argument("--final-report", type=Path)
    subject.add_argument("--unlock-receipt", type=Path)
    verifier = commands.add_parser("verify")
    verifier.add_argument("phase", choices=("screen", "unlock", "final"))
    for name in ("commitment", "receipts", "anchor-key", "custodian-key", *SCREEN):
        verifier.add_argument(f"--{name}", type=Path, required=True)
    for name in ("anchor-pin", "custodian-pin"):
        verifier.add_argument(f"--{name}", required=True)
    for name in ("screen-report", "final-report", *SEALED):
        verifier.add_argument(f"--{name}", type=Path)
    args = parser.parse_args()
    commands_by_name = {"commit": commitment, "receipt": receipt, "subject": subject_for, "verify": verify}
    try:
        sys.stdout.buffer.write(canonical(commands_by_name[args.command](args)))
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        print(f"lab-prereg: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
