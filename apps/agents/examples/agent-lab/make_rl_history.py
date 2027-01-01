"""Generate deterministic, artificial BTC/USD input for the offline split demo."""

import hashlib
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path


def generate(out: Path) -> None:
    def hour(index):
        return (start + timedelta(hours=index)).strftime("%Y-%m-%dT%H:%M:%SZ")

    start = datetime(2024, 1, 1, tzinfo=timezone.utc)
    out.mkdir(parents=True)
    lines = ["timestamp,open,close"]
    for i in range(312):
        lines.append(f"{hour(i)},{10000 + i % 31},{10000 + (i + 1) % 31}")
    raw = ("\n".join(lines) + "\n").encode()
    (out / "bars.csv").write_bytes(raw)
    source = {
        "venue": "synthetic", "rights": "locally generated test data", "symbol": "BTC/USD",
        "as_of": hour(312), "convention": "utc-hour-open",
    }
    plan = json.loads(Path(__file__).with_name("rl-protocol.json").read_bytes())
    plan["bars_sha256"] = hashlib.sha256(raw).hexdigest()
    plan["folds"] = [
        {"train_start": hour(24), "validation_start": hour(i), "test_start": hour(i + 24), "test_end": hour(i + 60)}
        for i in (216, 252)
    ]
    for name, value in (("source", source), ("plan", plan)):
        (out / f"{name}.json").write_bytes((json.dumps(value, indent=2) + "\n").encode())


if __name__ == "__main__":
    generate(Path(sys.argv[1]))
