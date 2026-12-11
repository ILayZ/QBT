"""Preserve a failing differential case and its shortest reproducing bar prefix."""

import json
import shutil
from pathlib import Path
from tempfile import mkdtemp


def run_checked(check, bars, work, case, failure_dir):
    try:
        check(bars)
    except Exception as original:
        failure_dir.mkdir(parents=True, exist_ok=True)
        dest = Path(mkdtemp(prefix="case-", dir=failure_dir))
        # Save the original first, including exceptions that cannot be replayed.
        shutil.copytree(work, dest / "original")
        evidence = dict(case=case, bars=len(bars), error=str(original))
        # Only shrink comparison failures. A broken CLI or a timeout is diagnostic
        # on its own and retrying every prefix can exhaust the CI time budget.
        if isinstance(original, (AssertionError, ValueError)):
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
