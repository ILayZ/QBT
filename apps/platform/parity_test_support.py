"""Helpers for independent CLI reference artifacts in service tests."""

import subprocess
import tempfile
from pathlib import Path

from shared import BINARY


def sample_comparison_artifacts() -> tuple[bytes, bytes]:
    """Generate the canonical sample ledger and HTML from the host CLI."""
    # The HTTP suite must not depend on the CLI smoke script's .e2e output.
    with tempfile.TemporaryDirectory(prefix="qbt-http-parity-") as directory:
        report = Path(directory) / "report.html"
        ledger = Path(directory) / "orders.csv"
        result = subprocess.run(
            [str(BINARY), "run", "--input", "data/sample_btc_1h.csv", "--strategy", "all", "--capital", "1800",
             "--order-amount", "10", "--daily-limit", "10", "--min-notional", "1",
             "--quote-currency", "USD", "--output", str(report), "--ledger", str(ledger)],
            timeout=60, capture_output=True, text=True,
        )
        assert result.returncode == 0, (result.stdout, result.stderr)
        return ledger.read_bytes(), report.read_bytes()
