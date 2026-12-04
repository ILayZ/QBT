import os
import subprocess
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.error import URLError
from urllib.request import urlopen

SDK = Path(__file__).resolve().parents[1]
ROOT = SDK.parents[1]
BASE = os.environ.get("QBT_TEST_URL", "http://127.0.0.1:8765").rstrip("/")


def read(path):
    with urlopen(BASE + path, timeout=5) as response:
        return response.read()


def main():
    deadline = time.monotonic() + 30
    while True:
        try:
            read("/healthz")
            break
        except URLError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.25)

    with TemporaryDirectory() as directory:
        out = Path(directory)
        run_id = subprocess.check_output([
            sys.executable, str(SDK / "examples/compare.py"),
            "--base-url", BASE, "--out", str(out),
        ], cwd=ROOT, text=True, timeout=90).strip()
        for name in ("report.html", "orders.csv", "manifest.json"):
            assert (out / name).read_bytes() == read(f"/v1/runs/{run_id}/artifacts/{name}"), name
        reference = Path(os.environ.get("QBT_TEST_LEDGER", ROOT / ".e2e/min.csv"))
        assert (out / "orders.csv").read_bytes() == reference.read_bytes()
    print("Python SDK live artifacts match direct HTTP and the CLI ledger")


if __name__ == "__main__":
    main()
