"""Preserve a failing differential case and its shortest reproducing bar prefix."""

import hashlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from tempfile import mkdtemp


class UnlocalizedDivergence(AssertionError):
    """The public aggregate has no stable first-event coordinate."""


def cli_identity(cli):
    """Collect immutable CLI identity once per comparison suite."""
    digest = hashlib.sha256()
    with cli.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    result = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=Path(__file__).resolve().parents[2],
        capture_output=True, text=True, check=False, timeout=5,
    ) if shutil.which("git") else None
    checkout = result.stdout.strip() if result is not None and result.returncode == 0 else None
    source = os.environ.get("QBT_REFERENCE_CLI_SOURCE_SHA")
    if source is not None and not re.fullmatch(r"[0-9a-f]{40}", source):
        raise ValueError("QBT_REFERENCE_CLI_SOURCE_SHA must be a full lowercase Git SHA")
    return {"filename": cli.name, "sha256": digest.hexdigest(), "harness_git_sha": checkout,
            "cli_source_git_sha": source}


def run_checked(check, bars, work, case, failure_dir, *, binary=None):
    try:
        check(bars)
    except Exception as original:
        failure_dir.mkdir(parents=True, exist_ok=True)
        dest = Path(mkdtemp(prefix="case-", dir=failure_dir))
        # Save the original first, including exceptions that cannot be replayed.
        shutil.copytree(work, dest / "original")
        evidence = dict(case=case, bars=len(bars), error=str(original), binary=binary)
        # Only shrink comparison failures. A broken CLI or a timeout is diagnostic
        # on its own and retrying every prefix can exhaust the CI time budget.
        if isinstance(original, AssertionError) and not isinstance(original, UnlocalizedDivergence):
            for length in range(2, len(bars) + 1):
                try:
                    check(bars[:length])
                except Exception as error:
                    if type(error) is type(original) and str(error) == str(original):
                        shutil.copytree(work, dest / "prefix")
                        evidence["shortest_reproducing_prefix"] = length
                        break
        (dest / "case.json").write_text(json.dumps(evidence, indent=2))
        raise RuntimeError(f"{case}: {original}; evidence: {dest}") from original
