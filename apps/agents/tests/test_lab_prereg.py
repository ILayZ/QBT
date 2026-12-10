from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys

import pytest

MODULE = [sys.executable, "-m", "apps.agents.lab_prereg"]
NAMES = ("plan", "prompt", "model", "dataset", "assumptions", "final-plan", "final-dataset")


def run(*args, **kwargs):
    return subprocess.run([str(x) for x in args], capture_output=True, check=True, **kwargs).stdout


@pytest.fixture
def rehearsal(tmp_path):
    if not shutil.which("openssl"):
        pytest.skip("OpenSSL is needed for detached-signature integration")
    artifacts = {}
    for name in (*NAMES, "screen-report", "final-report"):
        artifacts[name] = tmp_path / name
        artifacts[name].write_text(f"fixture: {name}\n")
    keys = {}
    for role in ("anchor", "custodian"):
        secret, public = tmp_path / f"{role}.private", tmp_path / f"{role}.pub"
        run("openssl", "genpkey", "-algorithm", "Ed25519", "-out", secret)
        run("openssl", "pkey", "-in", secret, "-pubout", "-out", public)
        der = run("openssl", "pkey", "-pubin", "-in", public, "-outform", "DER")
        keys[role] = (secret, public, hashlib.sha256(der).hexdigest())
    commit = tmp_path / "commit.json"
    private_inputs = ["--final-plan", artifacts["final-plan"], "--final-dataset", artifacts["final-dataset"]]
    screen_inputs = [part for name in NAMES[:-2] for part in (f"--{name}", artifacts[name])]
    commit.write_bytes(
        run(*MODULE, "commit", "--run", "fixture", "--outcome", "captured", *screen_inputs, *private_inputs)
    )
    common = ["--commitment", commit, "--receipts", tmp_path, *screen_inputs]
    for role, (_, public, pin) in keys.items():
        common.extend((f"--{role}-key", public, f"--{role}-pin", pin))
    screen = ["--screen-report", artifacts["screen-report"]]
    final = ["--final-report", artifacts["final-report"]]

    def sign(event, at, role=None):
        data = {
            "anchor": [],
            "unlock": screen,
            "report": [*screen, *final, "--unlock-receipt", tmp_path / "unlock.json"],
        }
        subject = json.loads(run(*MODULE, "subject", "--commitment", commit, *data[event]))["subject"]
        receipt, signature = tmp_path / f"{event}.json", tmp_path / f"{event}.sig"
        receipt.write_bytes(run(*MODULE, "receipt", "--event", event, "--subject", subject, "--at", at))
        key = keys[role or ("anchor" if event == "anchor" else "custodian")][0]
        run("openssl", "pkeyutl", "-sign", "-rawin", "-inkey", key, "-in", receipt, "-out", signature)

    sign("anchor", "2026-01-01T10:00:00Z")
    sign("unlock", "2026-01-01T11:00:00Z")
    sign("report", "2026-01-01T12:00:00Z")

    def verify(phase, **options):
        inputs = {"screen": [], "unlock": screen, "final": [*screen, *final, *private_inputs]}[phase]
        flags = [part for name, value in options.items() for part in (f"--{name.replace('_', '-')}", value)]
        return subprocess.run(
            [str(x) for x in [*MODULE, "verify", phase, *common, *inputs, *flags]],
            capture_output=True,
            check=False,
        )

    return artifacts, keys, sign, verify


def test_three_phase_cli(rehearsal):
    artifacts, _, _, verify = rehearsal
    for phase, state in (
        ("screen", "anchor_verified"),
        ("unlock", "unlock_verified"),
        ("final", "ready_for_human_review"),
    ):
        result = verify(phase)
        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout)["state"] == state
        assert json.loads(result.stdout)["outcome"] == "captured"
    artifacts["final-dataset"].unlink()
    assert verify("screen").returncode == verify("unlock").returncode == 0
    assert verify("final").returncode == 2


@pytest.mark.parametrize("name", [*NAMES, "screen-report", "final-report"])
def test_freeze_rejects_mutated_artifacts(rehearsal, name):
    artifacts, _, _, verify = rehearsal
    artifacts[name].write_text("different artifact\n")
    result = verify("final")
    assert result.returncode == 2
    assert not result.stdout
    assert b"digest" in result.stderr


def test_roles_and_order_must_match(rehearsal):
    _, keys, sign, verify = rehearsal
    assert verify("screen", anchor_pin="0" * 64).returncode == 2
    result = verify("screen", custodian_key=keys["anchor"][1], custodian_pin=keys["anchor"][2])
    assert b"distinct trusted keys" in result.stderr
    sign("unlock", "2026-01-01T11:00:00Z", "anchor")
    assert b"signature" in verify("unlock").stderr
    sign("unlock", "2026-01-01T09:00:00Z")
    assert b"anchor must precede human unlock" in verify("unlock").stderr
    sign("unlock", "2026-01-01T11:00:00Z")
    sign("report", "2026-01-01T10:30:00Z")
    assert b"human unlock must precede final report" in verify("final").stderr
    sign("report", "2026-01-01T12:00:00Z")
    sign("unlock", "2026-01-01T11:01:00Z")
    assert b"receipt does not bind" in verify("final").stderr
