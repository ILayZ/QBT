"""Signed one-shot hosted launcher for the frozen QBT timing experiment."""
import argparse
import base64
import hashlib
import http.client
import json
import os
import re
import subprocess
import tempfile
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from apps.agents.lab_collector import OPENROUTER_MODEL
from scripts import qbt_timing_collect as collect
from scripts import qbt_timing_replay as replay

REPOSITORY = "ILayZ/QBT"
WORKFLOW = ".github/workflows/qbt-timing-paid.yml"
PUBLIC_KEY = Path(".github/qbt-timing-approver.pub")
NAMESPACE = "qbt-timing-paid-v1"
PRINCIPAL = "qbt-timing-operator"
DRY_RUN = 49826345523
PROVIDER_CAP = Decimal("0.20")
MINIMUM_USD = Decimal(collect.BUDGET).scaleb(-9)
STAMP = "%Y-%m-%dT%H:%M:%SZ"


class GuardError(ValueError):
    """Fixed, secret-free validation message."""


def parse_expiry(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9T:Z-]{20}", value):
        raise GuardError("Expiry must be a UTC timestamp, YYYY-MM-DDTHH:MM:SSZ.")
    try:
        when = datetime.strptime(value, STAMP).replace(tzinfo=timezone.utc)
    except ValueError:
        raise GuardError("Expiry must be a valid UTC timestamp.") from None
    if when.strftime(STAMP) != value:
        raise GuardError("Expiry must be in canonical UTC form.")
    return when


def approval_message(sha, expires, *, now=None):
    if not isinstance(sha, str) or not re.fullmatch(r"[a-f0-9]{40}", sha):
        raise GuardError("Use the full trusted develop commit SHA.")
    when = parse_expiry(expires)
    now = now or datetime.now(timezone.utc)
    if not now < when <= now + timedelta(hours=24):
        raise GuardError("Approval expired or valid for more than 24 hours.")
    return replay.canonical({
        "version": NAMESPACE,
        "repository": REPOSITORY,
        "workflow": WORKFLOW,
        "ref": "refs/heads/develop",
        "commit": sha,
        "run_number": 1,
        "run_attempt": 1,
        "expires_utc": expires,
        "verified_dry_run": DRY_RUN,
        "freeze_sha256": collect.FREEZE,
        "holdout_sha256": collect.CANDLES,
        "requests_sha256": collect.REQUESTS_SHA256,
        "model": OPENROUTER_MODEL,
        "max_calls": collect.CALLS,
        "local_reservation_nano_usd": collect.BUDGET,
        "provider_key_cap_usd": str(PROVIDER_CAP),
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


def verify_signature(public_path, message, encoded):
    if not public_path.is_file():
        raise GuardError("No reviewed operator public key is pinned; paid workflow is disabled.")
    if not isinstance(encoded, str) or not 1 <= len(encoded) <= 4096:
        raise GuardError("Missing or oversized approval signature.")
    try:
        sig = base64.b64decode(encoded, validate=True).replace(b"\r\n", b"\n")
        words = public_path.read_text(encoding="ascii").strip().split()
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


def preflight(event, csv_path, env, *, public_path=PUBLIC_KEY):
    sha = checked_context(env)
    checkout = subprocess.check_output(["git", "rev-parse", "HEAD"], timeout=5).decode("ascii").strip()
    if sha != checkout:
        raise GuardError("Checked-out revision differs from the signed workflow revision.")
    inputs = json.loads(event.read_text())["inputs"]
    message = approval_message(sha, inputs.get("approval_expires_utc"))
    signature = inputs.get("approval_signature_base64")
    verify_signature(public_path, message, signature)
    collect.read_event(event, csv_path)
    cfg, jobs, plan = collect.prepare(csv_path)
    plan.update({
        "approval_sha256": hashlib.sha256(message).hexdigest(),
        "signature_sha256": hashlib.sha256(base64.b64decode(signature, validate=True)).hexdigest(),
        "verified_dry_run": DRY_RUN,
        "approved_workflow_sha": sha,
        "approved_until_utc": inputs["approval_expires_utc"],
    })
    return cfg, jobs, plan


def read_key_metadata(key):
    conn = http.client.HTTPSConnection("openrouter.ai", timeout=5)
    try:
        conn.request("GET", "/api/v1/key", headers={"Authorization": "Bearer " + key, "Accept": "application/json"})
        response = conn.getresponse()
        if response.status != 200:
            raise GuardError("OpenRouter key metadata preflight failed.")
        data = response.read(32769)
        if len(data) > 32768:
            raise GuardError("OpenRouter key metadata exceeded the allowed size.")
        return json.loads(data, parse_float=Decimal)["data"]
    finally:
        conn.close()


def check_key(key, *, fetch=read_key_metadata):
    if not isinstance(key, str) or not re.fullmatch(r"[!-~]{1,2048}", key, re.ASCII):
        raise GuardError("Dedicated OpenRouter key is missing or malformed.")
    meta = fetch(key)
    limit, left = meta["limit"], meta["limit_remaining"]
    def good(n):
        return type(n) in (int, Decimal) and Decimal(n).is_finite()

    if (not good(limit) or not good(left) or meta["limit_reset"] is not None
            or meta["is_management_key"] is not False or meta["is_provisioning_key"] is not False
            or not MINIMUM_USD <= left <= limit <= PROVIDER_CAP):
        raise GuardError("Key must have sufficient credit and a non-resetting cap of at most $0.20.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--approval-message", type=Path)
    mode.add_argument("--event", type=Path)
    parser.add_argument("--commit")
    parser.add_argument("--expires")
    parser.add_argument("--execute", action="store_true")
    args = parser.parse_args()
    if args.approval_message and args.execute:
        parser.error("--execute is only valid with --event")
    try:
        if args.approval_message is not None:
            with args.approval_message.open("xb") as f:
                f.write(approval_message(args.commit, args.expires))
            return
        with tempfile.TemporaryDirectory() as d:
            csv_path = Path(d) / "holdout.csv"
            cfg, jobs, plan = preflight(args.event, csv_path, os.environ)
            print(json.dumps(plan, sort_keys=True), flush=True)
            if args.execute:
                key = os.environ.get("QBT_LAB_AB_API_KEY")
                check_key(key)
                path = Path("qbt-timing-paid-results/journal.jsonl")
                path.parent.mkdir(exist_ok=True)
                print(json.dumps(collect.collect(cfg, jobs, plan, path, csv_path, key), sort_keys=True))
    except GuardError as exc:
        parser.exit(1, str(exc) + "\n")
    except (ValueError, OSError, TypeError, KeyError, http.client.HTTPException, subprocess.SubprocessError):
        parser.exit(1, "Paid experiment stopped without retries; inspect any retained journal.\n")


if __name__ == "__main__":
    main()
