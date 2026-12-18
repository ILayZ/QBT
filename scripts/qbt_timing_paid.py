"""Rehearse signed-plan verification offline for the frozen QBT timing experiment."""
import argparse
import base64
import hashlib
import json
import os
import re
import subprocess
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from apps.agents.lab_collector import OPENROUTER_MODEL
from scripts import qbt_timing_collect as collect
from scripts import qbt_timing_replay as replay

REPOSITORY = "ILayZ/QBT"
WORKFLOW = ".github/workflows/qbt-timing-paid.yml"
PUBLIC_KEY = Path(".github/qbt-timing-approver.pub")
NAMESPACE = "qbt-timing-paid-v2"
PRINCIPAL = "qbt-timing-operator"
DRY_RUN = 49826345523
PROPOSED_PROVIDER_CAP = "0.20"
STAMP = "%Y-%m-%dT%H:%M:%SZ"


class GuardError(ValueError):
    """Fixed, secret-free validation message."""


def parse_stamp(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9T:Z-]{20}", value):
        raise GuardError("Approval time must be a UTC timestamp, YYYY-MM-DDTHH:MM:SSZ.")
    try:
        when = datetime.strptime(value, STAMP).replace(tzinfo=timezone.utc)
    except ValueError:
        raise GuardError("Approval time must be a valid UTC timestamp.") from None
    if when.strftime(STAMP) != value:
        raise GuardError("Approval time must be in canonical UTC form.")
    return when


def approval_message(sha, issued, expires, key_sha256, *, now=None):
    if not isinstance(sha, str) or not re.fullmatch(r"[a-f0-9]{40}", sha):
        raise GuardError("Use the full trusted develop commit SHA.")
    if not isinstance(key_sha256, str) or not re.fullmatch(r"[a-f0-9]{64}", key_sha256):
        raise GuardError("Invalid public-key digest.")
    start, end = parse_stamp(issued), parse_stamp(expires)
    now = now or datetime.now(timezone.utc)
    if not start <= now < end or end - start > timedelta(hours=24):
        raise GuardError("Approval is not current or its signed window exceeds 24 hours.")
    return replay.canonical({
        "version": NAMESPACE,
        "repository": REPOSITORY,
        "workflow": WORKFLOW,
        "ref": "refs/heads/develop",
        "commit": sha,
        "run_number": 1,
        "run_attempt": 1,
        "issued_utc": issued,
        "expires_utc": expires,
        "approver_key_sha256": key_sha256,
        "verified_dry_run": DRY_RUN,
        "freeze_sha256": collect.FREEZE,
        "holdout_sha256": collect.CANDLES,
        "requests_sha256": collect.REQUESTS_SHA256,
        "model": OPENROUTER_MODEL,
        "max_calls": collect.CALLS,
        "local_reservation_nano_usd": collect.BUDGET,
        "provider_key_cap_usd": PROPOSED_PROVIDER_CAP,
    })


def checked_context(env):
    exact = {
        "GITHUB_ACTIONS": "true",
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_REPOSITORY": REPOSITORY,
        "GITHUB_REF": "refs/heads/develop",
        "GITHUB_RUN_NUMBER": "1",
        "GITHUB_RUN_ATTEMPT": "1",
        "GITHUB_WORKFLOW_REF": f"{REPOSITORY}/{WORKFLOW}@refs/heads/develop",
    }
    if any(env.get(k) != v for k, v in exact.items()):
        raise GuardError("Only the first manual attempt of the dedicated develop workflow can run.")
    if env.get("GITHUB_WORKFLOW_SHA") != env.get("GITHUB_SHA"):
        raise GuardError("Workflow and checkout commits must match.")
    return env.get("GITHUB_SHA")


def read_public_key(path):
    if not path.is_file():
        raise GuardError("No operator public key is pinned; signed verification is disabled.")
    key = path.read_bytes()
    if not 1 <= len(key) <= 4096:
        raise GuardError("Invalid public-key file size.")
    return key


def verify_signature(public_key, message, encoded):
    """Verify and return the exact newline-normalized signature bytes."""
    if not isinstance(encoded, str) or not 1 <= len(encoded) <= 4096:
        raise GuardError("Missing or oversized approval signature.")
    try:
        compact = re.sub(r"[\t\n\v\f\r ]+", "", encoded)
        sig = base64.b64decode(compact, validate=True).replace(b"\r\n", b"\n")
        words = public_key.decode("ascii").strip().split()
    except (ValueError, UnicodeError):
        raise GuardError("Malformed signature or pinned public key.") from None
    if (len(words) < 2 or words[0] != "ssh-ed25519"
            or not re.fullmatch(r"[A-Za-z0-9+/=]{68}", words[1])):
        raise GuardError("Pinned public key must use OpenSSH Ed25519 format.")
    if not sig.startswith(b"-----BEGIN SSH SIGNATURE-----\n") or len(sig) > 2048:
        raise GuardError("Malformed OpenSSH signature.")
    with tempfile.TemporaryDirectory() as d:
        allowed = Path(d) / "allowed_signers"
        signature_path = Path(d) / "approval.sig"
        allowed.write_text(f'{PRINCIPAL} namespaces="{NAMESPACE}" {words[0]} {words[1]}\n', encoding="ascii")
        signature_path.write_bytes(sig)
        verified = subprocess.run(
            ["ssh-keygen", "-Y", "verify", "-f", str(allowed), "-I", PRINCIPAL,
             "-n", NAMESPACE, "-s", str(signature_path)],
            input=message, capture_output=True, timeout=5, check=False,
        )
        if verified.returncode:
            raise GuardError("Signature does not authorize this exact run plan.")
    return sig


def preflight(event, csv_path, env, *, public_path=PUBLIC_KEY):
    sha = checked_context(env)
    checkout = subprocess.check_output(["git", "rev-parse", "HEAD"], timeout=5).decode("ascii").strip()
    if sha != checkout:
        raise GuardError("Checked-out revision differs from the signed workflow revision.")
    payload = json.loads(event.read_text())
    if not isinstance(payload, dict) or not isinstance(payload.get("inputs"), dict):
        raise GuardError("Signed verification event must contain an inputs object.")
    inputs = payload["inputs"]
    key = read_public_key(public_path)
    key_sha256 = hashlib.sha256(key).hexdigest()
    message = approval_message(
        sha, inputs.get("approval_issued_utc"), inputs.get("approval_expires_utc"), key_sha256,
    )
    signature = inputs.get("approval_signature_base64")
    verified_signature = verify_signature(key, message, signature)
    collect.read_event(event, csv_path)
    _, _, plan = collect.prepare(csv_path)
    plan.update({
        "approval_sha256": hashlib.sha256(message).hexdigest(),
        "signature_sha256": hashlib.sha256(verified_signature).hexdigest(),
        "verified_dry_run": DRY_RUN,
        "approved_workflow_sha": sha,
        "approval_issued_utc": inputs["approval_issued_utc"],
        "approved_until_utc": inputs["approval_expires_utc"],
        "approver_key_sha256": key_sha256,
    })
    return plan


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--approval-message", type=Path)
    mode.add_argument("--event", type=Path)
    parser.add_argument("--commit")
    parser.add_argument("--issued")
    parser.add_argument("--expires")
    parser.add_argument("--approver-public-key", type=Path)
    args = parser.parse_args()
    if args.event is not None and args.approver_public_key is not None:
        parser.error("--approver-public-key is only valid with --approval-message")
    try:
        if args.approval_message is not None:
            key = read_public_key(args.approver_public_key or PUBLIC_KEY)
            message = approval_message(
                args.commit, args.issued, args.expires, hashlib.sha256(key).hexdigest(),
            )
            try:
                with args.approval_message.open("xb") as f:
                    f.write(message)
            except FileExistsError:
                raise GuardError("Approval message output already exists; choose a new file.") from None
            return
        with tempfile.TemporaryDirectory() as d:
            csv_path = Path(d) / "holdout.csv"
            plan = preflight(args.event, csv_path, os.environ)
            print(json.dumps(plan, sort_keys=True), flush=True)
    except GuardError as exc:
        parser.exit(1, str(exc) + "\n")
    except (ValueError, OSError, TypeError, KeyError, subprocess.SubprocessError):
        parser.exit(1, "Signed verification stopped without retries.\n")


if __name__ == "__main__":
    main()
